"""Win32 background transport inside the original guarded Outbox workflow."""
from copy import deepcopy
from hashlib import sha256
import ctypes
from ctypes import wintypes as w
import json
from pathlib import Path
import re

from .delivery import PreflightFailure,RetryablePreflightFailure,NotSubmitted
from .mcp_group_delivery import MCPGroupDesktop
from .storage import now
from .wecom_background import DirectedWindow
from .wecom_window_delivery import WindowConversation,visual_text_matches,visual_text_pattern


class NativeGroupDelivery(MCPGroupDesktop):
    simulated=False
    test_only=False
    allowed_purposes=('ACK','ANSWER','CORRECTION')
    text_part_limit=300
    text_part_hard_limit=6000
    desktop_lock_timeout=20
    mention_first_part=True

    @staticmethod
    def _ocr_floor(message):
        # Retain real scores and exact glyph/word-boundary agreement for every
        # answer part. A short final part is not a different content standard.
        # The literal ACK, target and source identity checks retain .99.
        return .99 if message.body=='收到' else .98

    def _text_matches(self,message,actual):
        prefixes=[]
        row=self.store.one('SELECT run_id FROM outbox WHERE id=?',(message.batch_outbox_id or message.outbox_id,))
        run=self.store.one('SELECT input_json FROM runs WHERE id=?',(row['run_id'],)) if row and row['run_id'] else None
        if run:
            for option in json.loads(run[0]).get('student_question',{}).get('options',[]):
                word=(option.get('verified_text') or '').split()
                if re.fullmatch('[A-G]',option.get('label','')) and word:
                    prefixes.append(option['label']+' '+word[0])
        return visual_text_matches(actual,message.body,option_prefixes=prefixes)

    @staticmethod
    def validate_config(config):
        if (not isinstance(config,dict) or config.get('backend')!='NATIVE_GROUP'
                or config.get('input_environment')!='WIN32_BACKGROUND'
                or config.get('allow_real_send') is not True or config.get('platform')!='wecom'
                or not all(isinstance(config.get(k),str) and config[k].strip() for k in ('reviewer','verification_evidence'))
                or not isinstance(config.get('groups'),list) or not config['groups']):
            raise ValueError('VERIFIED_BACKGROUND_WINDOWS_GROUP_CONFIG_REQUIRED')
        keys=set()
        for group in config['groups']:
            recipe=group.get('window_recipe') or {}
            if (not isinstance(group.get('group_key'),str) or group['group_key'] in keys
                    or not isinstance(group.get('student_keys'),list)
                    or not group['student_keys'] and group.get('students_from_verified_source') is not True
                    or recipe.get('target_key')!=group['group_key'] or recipe.get('target_name')!=group.get('header_name')
                    or recipe.get('window',{}).get('process')!='WXWork'):
                raise ValueError('UNIQUE_REVIEWED_WINDOWS_GROUP_REQUIRED')
            keys.add(group['group_key'])
            if group.get('students_from_verified_source') is True:
                from datetime import datetime
                if not datetime.fromisoformat(group['active_after']).tzinfo:
                    raise ValueError('FORMAL_GROUP_ACTIVATION_TIME_REQUIRED')
            if 'source_message_ids' in group and (not isinstance(group['source_message_ids'],list)
                    or not group['source_message_ids'] or any(not isinstance(v,str) or not re.fullmatch('[a-f0-9]{64}',v) for v in group['source_message_ids'])):
                raise ValueError('EXPLICIT_ORIGINAL_SOURCE_MESSAGE_SCOPE_REQUIRED')
            for field in ('header','account'):
                if (not isinstance(recipe.get(field+'_box'),list) or len(recipe[field+'_box'])!=4
                        or not re.fullmatch('[0-9a-f]{64}',recipe.get(field+'_hash',''))):
                    raise ValueError('WINDOW_GROUP_IDENTITY_REGIONS_REQUIRED')
            for field in ('editor_box','outgoing_viewport','compose_point','send_point'):
                if not isinstance(recipe.get(field),list) or len(recipe[field])!=(2 if field.endswith('point') else 4):
                    raise ValueError('WINDOW_GROUP_CONTROLS_REQUIRED')
            bounds=recipe.get('display_bounds');window=recipe['window']
            if (not isinstance(bounds,list) or len(bounds)!=4 or any(type(v) is not int for v in bounds)
                    or any(type(window.get(k)) is not int for k in ('left','top','width','height'))
                    or not (bounds[0]<=window['left']<window['left']+window['width']<=bounds[2]
                        and bounds[1]<=window['top']<window['top']+window['height']<=bounds[3])):
                raise ValueError('WINDOW_OUTSIDE_AUTHORIZED_DISPLAY')

    def __init__(self,config,workspace,store,source_validator,*,native_factory=None):
        self.validate_config(config)
        if not callable(source_validator):raise ValueError('ACTUAL_GROUP_SOURCE_VALIDATOR_REQUIRED')
        self.config=deepcopy(config);self.workspace=Path(workspace).resolve();self.store=store
        self.source_validator=source_validator;self.guard=None
        self.lock_path=str(self.workspace/'data/windows-interactive-desktop.lock')
        self.journal_root=self.workspace/'data/private/native-group-delivery'
        self.journal_root.mkdir(parents=True,exist_ok=True)
        self.conversations={}

    def accepts_task(self,row):
        from .native_group_scope import manual_reply_hold
        if manual_reply_hold(self.store,row,self.workspace):return False
        binding=self.store.one('SELECT * FROM bindings WHERE id=?',(row['binding_id'],))
        return bool(binding and any(g['group_key']==binding['group_key'] and (binding['student_key'] in g['student_keys'] or g.get('students_from_verified_source') is True)
            and (not g.get('source_message_ids') or row['message_id'] in g['source_message_ids'])
            and self._within_time_scope(g,row) for g in self.config['groups']))

    def _within_time_scope(self,group,row):
        if group.get('students_from_verified_source') is not True:return True
        from datetime import datetime
        message=self.store.one('SELECT source_sent_at FROM messages WHERE id=?',(row['message_id'],))
        if not message or not message[0]:return False
        sent=datetime.fromisoformat(message[0]);cutoff=datetime.fromisoformat(group['active_after'])
        if sent.tzinfo is None:return False
        if sent>=cutoff:return True
        from .native_group_scope import SELECTED
        return bool(self.store.one('''SELECT 1 FROM collector_answer_tasks t JOIN audit a
            ON a.event=? AND json_extract(a.details,'$.message_id')=t.collector_message_id
            WHERE t.business_message_id=?''',(SELECTED,row['message_id'])))

    def authorize(self,message,*,read_only=False):
        from .workflow import Workflow
        from .delivery_batches import part_bound
        row=self.store.one('SELECT * FROM outbox WHERE id=?',(message.batch_outbox_id or message.outbox_id,))
        if row:
            from .native_group_scope import manual_reply_hold
            if manual_reply_hold(self.store,row,self.workspace):
                raise PreflightFailure('MANUAL_REPLY_REQUIRES_READBACK_NO_DUPLICATE_SEND')
        binding=self.store.one('SELECT * FROM bindings WHERE id=?',(message.binding_id,))
        groups=[g for g in self.config['groups'] if g['group_key']==message.group_key and
            (message.student_key in g['student_keys'] or g.get('students_from_verified_source') is True)]
        if (len(groups)!=1 or not row or row['purpose'] not in self.allowed_purposes or row['simulated']!=0
                or not binding or not binding['verified'] or row['binding_id']!=binding['id']
                or (binding['group_key'],binding['student_key'])!=(message.group_key,message.student_key)):
            raise PreflightFailure('ORIGINAL_BOUND_BACKGROUND_GROUP_TASK_REQUIRED')
        if groups[0].get('source_message_ids') and row['message_id'] not in groups[0]['source_message_ids']:
            raise PreflightFailure('BACKGROUND_TASK_OUTSIDE_AUTHORIZED_SOURCE_SCOPE')
        if not self._within_time_scope(groups[0],row):
            raise PreflightFailure('BACKGROUND_TASK_OUTSIDE_AUTHORIZED_TIME_SCOPE')
        expected=Workflow(self.store)._bound(row)
        if row['purpose']!='ACK':expected=part_bound(self.store,row,expected,reconcile=read_only)
        if expected!=message or row['purpose']=='ACK' and message.body!='收到':
            raise PreflightFailure('BACKGROUND_GROUP_BODY_OR_PART_CHANGED')
        if self.source_validator(self.store,row) is not True:raise PreflightFailure('ACTUAL_GROUP_SOURCE_REQUIRED')
        if groups[0].get('students_from_verified_source') is True:
            # Revalidate the original native account and group receipt, not just
            # a matching display name or a newly created business binding.
            from .native_group_scope import scope
            authorized,_=scope(self.workspace)
            matching=[g for g in authorized['groups'] if g['group_key']==message.group_key]
            if len(matching)!=1 or matching[0]['window_recipe']!=groups[0]['window_recipe']:
                raise PreflightFailure('FORMAL_NATIVE_GROUP_BINDING_CHANGED')
        return groups[0]

    def _conversation(self,message,*,guard=True):
        group=self.authorize(message,read_only=not guard);key=group['group_key']
        if key not in self.conversations:self.conversations[key]=WindowConversation(self.workspace,group['window_recipe'])
        conversation=self.conversations[key]
        conversation.read_old_context_text=False
        # Full source/quality validation brackets input in preflight/send.
        # Captures and individual Win32 messages recheck live authority, not
        # the entire fixed teaching repository on every mouse event.
        conversation.guard=(lambda:self._typing_guard(message)) if guard else (lambda:self.authorize(message,read_only=True))
        conversation.interaction_guard=(lambda:self._typing_guard(message)) if guard else (lambda:self.authorize(message,read_only=True))
        return conversation

    @staticmethod
    def _point(controller,frame,point):
        from .native_group_setup import _point
        return _point(controller,frame,point)

    def preflight(self,message):
        self._guard(message)
        reviewed=self._reviewed_draft(message)
        if self._path(message).exists() and not reviewed:
            raise PreflightFailure('EXISTING_ATTEMPT_READ_ONLY_RECONCILIATION_REQUIRED')
        if '\r' in message.body or '\n' in message.body and not self._multiline_ready(self.authorize(message)):
            raise PreflightFailure('BACKGROUND_MULTILINE_INPUT_NOT_YET_VERIFIED')
        try:
            frame=self._conversation(message).observe()
            if reviewed:
                whole=reviewed['draft_review'].get('prefix_characters',len(message.body))==len(message.body)
                deferred=whole and bool(reviewed['draft_review']['frame'].get('editor_scroll_readback'))
                # A complete reviewed draft is never retyped. Its mandatory
                # fresh whole-editor check runs once inside send(), immediately
                # before the gesture; preflight only admits its occupied view.
                unchanged=bool(frame['editor_text']) if deferred else (
                    self._text_matches(message,frame['editor_text']) if whole else frame['editor_text']==reviewed['draft_review']['frame']['editor_text'])
                if (not unchanged
                        or (not deferred and frame['editor_confidence']<self._ocr_floor(message)) or frame['outgoing']!=reviewed['before']['outgoing']):
                    raise PreflightFailure('REVIEWED_BACKGROUND_DRAFT_CHANGED')
            elif frame['editor_text']:raise PreflightFailure('GROUP_EDITOR_OCCUPIED')
            DirectedWindow(self.workspace,frame,guard=lambda:self._typing_guard(message)).check()
        except ValueError as error:
            if str(error) in ('WECOM_IN_USE_BY_OPERATOR','WECOM_BECAME_FOREGROUND',
                    'INTERACTIVE_DESKTOP_UNAVAILABLE','PHYSICAL_MODIFIER_OR_BUTTON_PRESSED'):
                raise RetryablePreflightFailure('WINDOW_UNAVAILABLE') from error
            raise PreflightFailure(str(error)) from error

    def _multiline_ready(self,group):
        """Only a real original-Outbox test receipt enables this client feature."""
        path=self.workspace/'data/private/production/native-multiline-capability.json'
        if not path.is_file():return False
        try:
            from .wecom_native_history import checked_file
            proof=json.loads(path.read_text(encoding='utf8'))
            row=self.store.one('SELECT * FROM outbox WHERE id=?',(proof['outbox_id'],))
            binding=self.store.one('SELECT * FROM bindings WHERE id=?',(row['binding_id'],)) if row else None
            if (proof['format_version']!=1 or proof['wire_format']!='LF_AS_UNICODE_LINE_SEPARATOR'
                    or not row or row['state']!='SENT_UI_CONFIRMED' or row['purpose']!='PROGRESS'
                    or row['simulated']!=0 or row['review_status']!='OPERATOR_AUTHORIZED'
                    or row['body']!='后台第一行\n后台第二行' or not binding
                    or binding['group_key']!='OPERATOR_TEST_ONLY' or binding['student_key']!=proof['target_key']):return False
            journal=json.loads(checked_file(proof['journal_path'],proof['journal_sha256'],self.workspace).read_text(encoding='utf8'))
            if (journal['state']!='UI_CONFIRMED' or journal['outbox_id']!=row['id']
                    or journal['body_hash']!=sha256(row['body'].encode()).hexdigest()
                    or journal['recipe']['authorized_test'] is not True or journal['recipe']['target_name']!='测试'
                    or journal['recipe']['target_key']!=proof['target_key']
                    or journal['before']['window']!=group['window_recipe']['window']
                    or journal['after']['window']!=journal['before']['window']
                    or journal['receipt']['confirmed'] is not True or journal['receipt']['simulated'] is not False
                    or journal['receipt']['source_student_delivered'] is not False):return False
            for frame in (journal['before'],journal['after']):
                checked_file(frame['path'],frame['sha256'],self.workspace)
            checks=self.store.all("SELECT evidence FROM delivery_checks WHERE outbox_id=? AND status='SENT_UI_CONFIRMED'",(row['id'],))
            return any(json.loads(record[0])==journal['receipt'] for record in checks)
        except (KeyError,ValueError,OSError,TypeError):return False

    def _reviewed_draft(self,message):
        path=self._path(message)
        if not path.is_file():return None
        record=json.loads(path.read_text(encoding='utf8'))
        if (record.get('state')!='DRAFT_REVIEWED' or record.get('submission_attempted') is not False
                or not record.get('draft_review') or any(record.get(k)!=getattr(message,k)
                    for k in ('outbox_id','binding_id','group_key','student_key','body_hash'))):return None
        return record

    def review_unsubmitted_draft(self,message,*,actor,evidence):
        """Read-only exact reuse after a proven pre-submit failure, never UNKNOWN."""
        if not all(isinstance(v,str) and v.strip() for v in (actor,evidence)):
            raise ValueError('EXPLICIT_BACKGROUND_DRAFT_REVIEW_REQUIRED')
        self.authorize(message)
        row=self.store.one('SELECT * FROM outbox WHERE id=?',(message.batch_outbox_id or message.outbox_id,))
        path=self._path(message)
        if not path.exists():
            # A failed preflight never reached input. Read the now-empty real
            # editor and preserve that current baseline; do not demand a draft
            # that this task demonstrably never typed.
            start=self.store.one("SELECT id FROM audit WHERE outbox_id=? AND event='TASK_SEND_STARTED' ORDER BY id DESC LIMIT 1",(row['id'],)) if row else None
            failure=self.store.one("SELECT id,details FROM audit WHERE outbox_id=? AND event='SEND_PREFLIGHT_FAILED' ORDER BY id DESC LIMIT 1",(row['id'],)) if row else None
            proof=json.loads(failure['details']) if failure else {}
            if (not row or row['state']!='FAILED' or row['sent_at'] or not start or not failure
                    or failure['id']<=start['id'] or proof.get('submission_attempted') is not False
                    or proof.get('reason')!=row['last_error']
                    or self.store.one("SELECT 1 FROM audit WHERE outbox_id=? AND event='SEND_STARTED' AND id>?",(row['id'],start['id']))):
                raise ValueError('PRE_INPUT_PREFLIGHT_FAILURE_NOT_PROVEN')
            frame=self._conversation(message,guard=False).observe()
            if frame['editor_text']:raise ValueError('ORIGINAL_TARGET_EDITOR_STILL_OCCUPIED')
            record=dict(outbox_id=message.outbox_id,binding_id=message.binding_id,group_key=message.group_key,
                student_key=message.student_key,body_hash=message.body_hash,before=frame,
                state='DRAFT_REVIEWED',input_environment='WIN32_BACKGROUND',created_at=now(),submission_attempted=False,
                draft_review=dict(actor=actor,evidence=evidence,at=now(),frame=frame,prefix_characters=0,
                    remaining_characters=len(message.body),pre_input_failure_audit_id=failure['id']))
            self._save(path,record,exclusive=True)
            return dict(state='DRAFT_REVIEWED',submission_attempted=False,input_performed=False,empty_editor_verified=True)
        record=json.loads(path.read_text(encoding='utf8'))
        if (not row or row['state']!='FAILED' or record.get('state')!='DRAFT_REQUIRES_REVIEW'
                or record.get('submission_attempted') is not False
                or any(record.get(k)!=getattr(message,k) for k in ('outbox_id','binding_id','group_key','student_key','body_hash'))):
            raise ValueError('ONLY_PROVEN_UNSUBMITTED_BACKGROUND_DRAFT_MAY_BE_REUSED')
        conversation=self._conversation(message,guard=False)
        frame=conversation.observe()
        if frame.get('editor_ocr_rows'):frame=conversation.read_editor_all(frame)
        actual=frame['editor_text']
        matches=list(re.finditer(visual_text_pattern(actual),message.body)) if actual.strip() else []
        prefix=matches[0].end() if len(matches)==1 and matches[0].start()==0 else None
        if self._text_matches(message,actual):prefix=len(message.body)
        if prefix is None and actual.strip():
            frame=self._conversation(message,guard=False).read_editor_all(frame);actual=frame['editor_text']
            matches=list(re.finditer(visual_text_pattern(actual),message.body))
            prefix=matches[0].end() if len(matches)==1 and matches[0].start()==0 else None
            if self._text_matches(message,actual):prefix=len(message.body)
        if (prefix is None or frame['editor_confidence']<self._ocr_floor(message) or frame['outgoing']!=record['before']['outgoing']
                or record['before'].get('editor_text','')):
            raise ValueError('EXACT_ORIGINAL_BACKGROUND_DRAFT_REQUIRED')
        record.update(state='DRAFT_REVIEWED',draft_review=dict(actor=actor,evidence=evidence,at=now(),frame=frame,
            prefix_characters=prefix,remaining_characters=len(message.body)-prefix))
        self._save(self._path(message),record)
        return dict(state='DRAFT_REVIEWED',submission_attempted=False,input_performed=False)

    def _typing_guard(self,message):
        """Check live authority per character; full validation brackets input.

        The complete original preflight/quality/source checks still run before
        input, after input and on the separate send gesture. Running pinned Git
        source validation twice per WM_CHAR made a 300-character draft take
        over twenty minutes while owning the desktop lock.
        """
        from .workflow import Workflow
        from .delivery_batches import part_bound
        flow=Workflow(self.store)
        row=self.store.one('SELECT * FROM outbox WHERE id=?',(message.batch_outbox_id or message.outbox_id,))
        if (getattr(self,'native_pause_requested',lambda:False)() or flow._stopped() or not row or row['state'] not in ('PENDING','SENDING')
                or flow._delivery_mode(row)!='AUTO' or not self.accepts_task(row)):
            raise ValueError('AUTOMATIC_DELIVERY_STATE_OR_AUTHORITY_CHANGED')
        expected=flow._bound(row)
        if row['purpose']!='ACK':expected=part_bound(self.store,row,expected)
        binding=self.store.one('SELECT * FROM bindings WHERE id=?',(message.binding_id,))
        if (expected!=message or not binding or not binding['verified']
                or (binding['group_key'],binding['student_key'])!=(message.group_key,message.student_key)):
            raise ValueError('AUTOMATIC_DELIVERY_BINDING_CHANGED')
        if row['run_id']:
            current=self.store.one('''SELECT q.current_version,q.context_revision FROM runs r
                JOIN questions q ON q.id=r.question_id WHERE r.id=?''',(row['run_id'],))
            if not current or tuple(current)!=(row['question_version'],row['context_revision']):
                raise ValueError('AUTOMATIC_DELIVERY_VERSION_CHANGED')

    def send(self,message):
        # Nothing in this preparation can submit a message. Classify failures
        # here as unsubmitted instead of creating a false SEND_UNKNOWN.
        try:
            self._guard(message);conversation=self._conversation(message);before=conversation.observe()
            reviewed=self._reviewed_draft(message)
            if reviewed and reviewed['draft_review']['frame'].get('editor_scroll_readback'):
                before=conversation.read_editor_all(before)
        except Exception as error:
            prior=self._path(message)
            if prior.is_file():
                saved=json.loads(prior.read_text(encoding='utf8'))
                if saved.get('submission_attempted') is True or saved.get('submission_started_at'):
                    raise
                reason=str(error)
                saved['pre_submission_observation_failure']=reason if re.fullmatch('[A-Z][A-Z0-9_]{1,100}',reason) else type(error).__name__
                self._save(prior,saved)
            raise NotSubmitted('PRE_SUBMISSION_CHECK_FAILED') from error
        if before['editor_text'] and not reviewed:raise NotSubmitted('PRE_SUBMISSION_CHECK_FAILED')
        record=reviewed or dict(outbox_id=message.outbox_id,binding_id=message.binding_id,group_key=message.group_key,
            student_key=message.student_key,body_hash=message.body_hash,before=before,state='BEFORE_INPUT',
            input_environment='WIN32_BACKGROUND',created_at=now())
        path=self._path(message)
        if not reviewed:self._save(path,record,exclusive=True)
        try:
            if reviewed:
                if before['outgoing']!=record['before']['outgoing']:raise ValueError('BACKGROUND_DRAFT_BASELINE_CHANGED')
                prefix=reviewed['draft_review'].get('prefix_characters',len(message.body))
                unchanged=self._text_matches(message,before['editor_text']) if prefix==len(message.body) else before['editor_text']==reviewed['draft_review']['frame']['editor_text']
                if not unchanged:raise ValueError('REVIEWED_BACKGROUND_DRAFT_CHANGED')
                if prefix<len(message.body):
                    controller=DirectedWindow(self.workspace,before,guard=lambda:self._typing_guard(message))
                    rows=before.get('editor_ocr_rows')
                    if prefix==0 and not before['editor_text']:
                        point=conversation.recipe['compose_point']
                    else:
                        if not rows:raise ValueError('ACTUAL_DRAFT_END_POSITION_REQUIRED')
                        box=conversation.recipe['editor_box'];last=rows[-1]['box']
                        point=[box[0]+max(p[0] for p in last)+3,
                               box[1]+round(sum(p[1] for p in last)/len(last))]
                    from .native_group_setup import _click
                    _click(controller,before,point)
                    # Append only the read-back original prefix's missing tail.
                    controller.type_text(message.body[prefix:].replace('\n','\u2028'))
                    draft=conversation.observe()
                else:draft=before
            else:
                controller=DirectedWindow(self.workspace,before,guard=lambda:self._typing_guard(message))
                from .native_group_setup import _click
                _click(controller,before,conversation.recipe['compose_point'])
                if '\n' in message.body and not self._multiline_ready(self.authorize(message)):
                    raise ValueError('BACKGROUND_MULTILINE_INPUT_NOT_YET_VERIFIED')
                controller.type_text(message.body.replace('\n','\u2028'))
                draft=conversation.observe()
            if not self._text_matches(message,draft['editor_text']):draft=conversation.read_editor_all(draft)
            if not self._text_matches(message,draft['editor_text']) or draft['editor_confidence']<self._ocr_floor(message):
                raise ValueError('EXACT_BACKGROUND_DRAFT_REQUIRED')
            self._guard(message)
        except Exception as error:
            reason=str(error)
            record.update(state='DRAFT_REQUIRES_REVIEW',submission_attempted=False,
                failure_reason=reason if re.fullmatch('[A-Z][A-Z0-9_]{1,100}',reason) else type(error).__name__)
            if 'draft' in locals():record['last_unsubmitted_draft']=draft
            self._save(path,record)
            raise NotSubmitted('DRAFT_VERIFICATION_FAILED') from error
        record.update(state='SUBMISSION_UNCONFIRMED',submission_attempted=True,submission_started_at=now(),draft=draft)
        self._save(path,record)
        # Exactly one send gesture after durable intent. Exceptions here remain
        # uncertain; neither this adapter nor its worker repeats that gesture.
        controller=DirectedWindow(self.workspace,draft,guard=lambda:self._typing_guard(message))
        from .native_group_setup import _click
        _click(controller,draft,conversation.recipe['send_point'])
        return self.reconcile(message)

    def prove_unsubmitted(self,message):
        """Explicit forensic read only; never resolve a genuine send intent."""
        from .wecom_native_history import checked_file
        self.authorize(message,read_only=True)
        path=self._path(message);raw=path.read_bytes();record=json.loads(raw)
        review=record.get('draft_review') or {}
        if (record.get('state')!='DRAFT_REVIEWED' or record.get('submission_attempted') is not False
                or record.get('submission_started_at') or review.get('remaining_characters')!=0
                or review.get('prefix_characters')!=len(message.body)
                or any(record.get(k)!=getattr(message,k) for k in
                    ('outbox_id','binding_id','group_key','student_key','body_hash'))):
            raise ValueError('NO_SUBMISSION_INTENT_AND_COMPLETE_REVIEW_REQUIRED')
        conversation=self._conversation(message,guard=False)
        after=conversation.read_editor_all(conversation.observe())
        if (after['outgoing']!=record['before']['outgoing'] or not self._text_matches(message,after['editor_text'])
                or after['editor_confidence']<self._ocr_floor(message)):
            raise ValueError('UNCHANGED_OUTGOING_AND_COMPLETE_ORIGINAL_DRAFT_REQUIRED')
        frozen=path.with_name('unsubmitted-'+sha256(raw).hexdigest()+'.json')
        if frozen.exists():checked_file(frozen,sha256(raw).hexdigest(),self.workspace)
        else:
            with frozen.open('xb') as stream:stream.write(raw)
        return dict(non_submission_verified=True,confirmed=False,simulated=False,
            outbox_id=message.outbox_id,binding_id=message.binding_id,group_key=message.group_key,
            student_key=message.student_key,body_hash=message.body_hash,workspace=str(self.workspace),
            native_journal_path=str(frozen),native_journal_sha256=sha256(raw).hexdigest(),
            before=record['before'],after=after,submission_attempted=False,text_input_performed=False,
            send_performed=False,viewport_navigation_performed=True,verified_at=now(),
            method='FROZEN_NO_INTENT_FULL_DRAFT_UNCHANGED_CONTEXT',source_student_delivered=False)

    @staticmethod
    def verify_unsubmitted(proof):
        from .wecom_native_history import checked_file
        try:
            if (proof['non_submission_verified'] is not True or proof['confirmed'] is not False
                    or proof['simulated'] is not False or proof['submission_attempted'] is not False
                    or proof['send_performed'] is not False or proof['text_input_performed'] is not False
                    or proof['method']!='FROZEN_NO_INTENT_FULL_DRAFT_UNCHANGED_CONTEXT'):return False
            root=Path(proof['workspace'])
            record=json.loads(checked_file(proof['native_journal_path'],proof['native_journal_sha256'],root).read_text(encoding='utf8'))
            if (record['state']!='DRAFT_REVIEWED' or record['submission_attempted'] is not False
                    or record.get('submission_started_at') or record['draft_review']['remaining_characters']!=0
                    or record['before']!=proof['before'] or proof['before']['outgoing']!=proof['after']['outgoing']
                    or proof['before']['window']!=proof['after']['window']
                    or proof['after']['editor_confidence']<.98
                    or not proof['after'].get('editor_scroll_readback')
                    or ''.join(record['draft_review']['frame']['editor_text'].split())!=''.join(proof['after']['editor_text'].split())
                    or any(record[k]!=proof[k] for k in ('outbox_id','binding_id','group_key','student_key','body_hash'))):return False
            for frame in (proof['before'],proof['after']):checked_file(frame['path'],frame['sha256'],root)
            for frame in proof['after']['editor_scroll_readback']:checked_file(frame['path'],frame['sha256'],root)
            return True
        except (KeyError,ValueError,OSError,TypeError):return False

    def _readback_baseline(self,message,record,after,recipe):
        """Use the real pre-submit draft frame across a proven client restart.

        A resumed draft retains its historical before-input capture. The
        sender also freezes the current full draft BEFORE submission intent.
        It is a valid context bridge only with the exact unchanged old own
        bubbles, body, target pins, pixels and capture-before-intent ordering.
        """
        before=record['before'];draft=record.get('draft')
        if not draft or draft.get('window')!=after.get('window') or draft.get('outgoing')!=before.get('outgoing'):
            return before
        try:
            from datetime import datetime
            from PIL import Image
            from .wecom_native_history import checked_file
            from .wecom_background import identity_matches
            if (not self._text_matches(message,draft['editor_text'])
                    or draft['editor_confidence']<self._ocr_floor(message)
                    or datetime.fromisoformat(draft['observed_at'])>datetime.fromisoformat(record['submission_started_at'])):
                return before
            checked_file(before['path'],before['sha256'],self.workspace)
            path=checked_file(draft['path'],draft['sha256'],self.workspace)
            with Image.open(path) as image:
                if not all(identity_matches(image,recipe,k) for k in ('account','header')):return before
        except (KeyError,ValueError,OSError,TypeError):return before
        record['readback_baseline']=dict(path=draft['path'],sha256=draft['sha256'],
            observed_at=draft['observed_at'],original_before_retained=True,
            method='FROZEN_COMPLETE_DRAFT_SAME_OUTGOING_BEFORE_SUBMISSION')
        return draft

    def reconcile(self,message):
        self.authorize(message,read_only=True);path=self._path(message)
        if not path.is_file():return dict(confirmed=False,simulated=False,reason='BACKGROUND_SEND_BASELINE_MISSING')
        record=json.loads(path.read_text(encoding='utf8'))
        if (record.get('state') not in ('SUBMISSION_UNCONFIRMED','UI_CONFIRMED')
                or any(record.get(k)!=getattr(message,k) for k in ('outbox_id','binding_id','group_key','student_key','body_hash'))):
            return dict(confirmed=False,simulated=False,reason='BACKGROUND_SEND_INTENT_CHANGED')
        from .receipt_diagnostics import evaluate,unconfirmed_exception
        after=None;readback=None;failure=None
        try:
            conversation=self._conversation(message,guard=False);after=conversation.observe()
            baseline=self._readback_baseline(message,record,after,conversation.recipe)
            readback=evaluate(conversation,baseline,after,lambda text:self._text_matches(message,text),self._ocr_floor(message))
            confirmed=readback['confirmed']
        except Exception as error:
            failure=unconfirmed_exception(error,False);confirmed=False
        receipt=dict(confirmed=confirmed,simulated=False,outbox_id=message.outbox_id,binding_id=message.binding_id,
            group_key=message.group_key,student_key=message.student_key,body_hash=message.body_hash,
            transport='NATIVE_GROUP_WIN32_BACKGROUND',evidence=str(path),server_receipt=False,
            verification_method='UNIQUE_APPENDED_OWN_BUBBLE_GLYPHS_AND_WORD_BOUNDARIES_EMPTY_EDITOR',
            readback_mode='SINGLE_PASS',submission_started_at=record.get('submission_started_at'),
            foreground_activation_requested=False,host_focus_activation=None,
            host_focus_activation_verified=False,global_pointer_input=False,clipboard_accessed=False)
        if readback:
            record['readback']=readback
            receipt.update(readback_reason=readback['readback_reason'],checks=readback['checks'],
                text_confidence=readback['confidence'],failure_reasons=readback['failure_reasons'])
            if not confirmed:
                from .error_catalog import describe
                receipt['diagnostic']=describe(readback['readback_reason'],'delivery')
        if failure:
            record['last_readback_error']=failure;receipt.update({k:v for k,v in failure.items() if k not in ('confirmed','simulated')})
        if confirmed:receipt['confirmed_at']=record.get('confirmed_at') or now()
        record.update(state='UI_CONFIRMED' if confirmed else 'SUBMISSION_UNCONFIRMED',receipt=receipt)
        if after is not None:record['after']=after
        if confirmed:record['confirmed_at']=receipt['confirmed_at']
        self._save(path,record)
        return receipt
