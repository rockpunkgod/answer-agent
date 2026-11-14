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
from .wecom_window_delivery import WindowConversation


class NativeGroupDelivery(MCPGroupDesktop):
    simulated=False
    test_only=False
    allowed_purposes=('ACK','ANSWER','CORRECTION')
    text_part_limit=300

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

    def authorize(self,message):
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
        if row['purpose']!='ACK':expected=part_bound(self.store,row,expected)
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
        group=self.authorize(message);key=group['group_key']
        if key not in self.conversations:self.conversations[key]=WindowConversation(self.workspace,group['window_recipe'])
        conversation=self.conversations[key]
        conversation.guard=(lambda:self._guard(message)) if guard else (lambda:self.authorize(message))
        return conversation

    @staticmethod
    def _point(controller,frame,point):
        from PIL import Image
        rect=w.RECT();controller.native.user.GetClientRect.argtypes=[w.HWND,ctypes.POINTER(w.RECT)]
        if not controller.native.user.GetClientRect(frame['window']['handle'],ctypes.byref(rect)):
            raise ValueError('NATIVE_CLIENT_RECT_UNAVAILABLE')
        with Image.open(frame['path']) as image:box=image.getbbox()
        return [round(point[0]*rect.right/box[2]),round(point[1]*rect.bottom/box[3])]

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
                if frame['editor_text']!=message.body or frame['editor_confidence']<.99 or frame['outgoing']!=reviewed['before']['outgoing']:
                    raise PreflightFailure('REVIEWED_BACKGROUND_DRAFT_CHANGED')
            elif frame['editor_text']:raise PreflightFailure('GROUP_EDITOR_OCCUPIED')
            DirectedWindow(self.workspace,frame,guard=lambda:self._guard(message)).check()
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
        row=self.store.one('SELECT state FROM outbox WHERE id=?',(message.outbox_id,))
        record=json.loads(self._path(message).read_text(encoding='utf8'))
        if (row['state']!='FAILED' or record.get('state')!='DRAFT_REQUIRES_REVIEW'
                or record.get('submission_attempted') is not False
                or any(record.get(k)!=getattr(message,k) for k in ('outbox_id','binding_id','group_key','student_key','body_hash'))):
            raise ValueError('ONLY_PROVEN_UNSUBMITTED_BACKGROUND_DRAFT_MAY_BE_REUSED')
        frame=self._conversation(message,guard=False).observe()
        if frame['editor_text']!=message.body or frame['editor_confidence']<.99 or frame['outgoing']!=record['before']['outgoing']:
            raise ValueError('EXACT_ORIGINAL_BACKGROUND_DRAFT_REQUIRED')
        record.update(state='DRAFT_REVIEWED',draft_review=dict(actor=actor,evidence=evidence,at=now(),frame=frame))
        self._save(self._path(message),record)
        return dict(state='DRAFT_REVIEWED',submission_attempted=False,input_performed=False)

    def send(self,message):
        self._guard(message);conversation=self._conversation(message);before=conversation.observe()
        reviewed=self._reviewed_draft(message)
        if before['editor_text'] and not reviewed:raise NotSubmitted('PRE_SUBMISSION_CHECK_FAILED')
        record=reviewed or dict(outbox_id=message.outbox_id,binding_id=message.binding_id,group_key=message.group_key,
            student_key=message.student_key,body_hash=message.body_hash,before=before,state='BEFORE_INPUT',
            input_environment='WIN32_BACKGROUND',created_at=now())
        path=self._path(message)
        if not reviewed:self._save(path,record,exclusive=True)
        try:
            if reviewed:
                if before['outgoing']!=record['before']['outgoing']:raise ValueError('BACKGROUND_DRAFT_BASELINE_CHANGED')
                draft=before
            else:
                controller=DirectedWindow(self.workspace,before,guard=lambda:self._guard(message))
                from .native_group_setup import _click
                _click(controller,before,conversation.recipe['compose_point'])
                if '\n' in message.body and not self._multiline_ready(self.authorize(message)):
                    raise ValueError('BACKGROUND_MULTILINE_INPUT_NOT_YET_VERIFIED')
                controller.type_text(message.body.replace('\n','\u2028'))
                draft=conversation.observe()
            if draft['editor_text']!=message.body or draft['editor_confidence']<.99:
                raise ValueError('EXACT_BACKGROUND_DRAFT_REQUIRED')
            self._guard(message)
        except Exception as error:
            record.update(state='DRAFT_REQUIRES_REVIEW',submission_attempted=False)
            self._save(path,record)
            raise NotSubmitted('DRAFT_VERIFICATION_FAILED') from error
        record.update(state='SUBMISSION_UNCONFIRMED',submission_attempted=True,submission_started_at=now(),draft=draft)
        self._save(path,record)
        # Exactly one send gesture after durable intent. Exceptions here remain
        # uncertain; neither this adapter nor its worker repeats that gesture.
        controller=DirectedWindow(self.workspace,draft,guard=lambda:self._guard(message))
        from .native_group_setup import _click
        _click(controller,draft,conversation.recipe['send_point'])
        return self.reconcile(message)

    def reconcile(self,message):
        self.authorize(message);path=self._path(message)
        if not path.is_file():return dict(confirmed=False,simulated=False,reason='BACKGROUND_SEND_BASELINE_MISSING')
        record=json.loads(path.read_text(encoding='utf8'))
        if (record.get('state') not in ('SUBMISSION_UNCONFIRMED','UI_CONFIRMED')
                or any(record.get(k)!=getattr(message,k) for k in ('outbox_id','binding_id','group_key','student_key','body_hash'))):
            return dict(confirmed=False,simulated=False,reason='BACKGROUND_SEND_INTENT_CHANGED')
        conversation=self._conversation(message,guard=False);after=conversation.observe()
        text,confidence=conversation.read_bubble(after) if after['boxes'] else ('',0)
        confirmed=bool(not after['editor_text'] and (conversation.appended(record['before'],after)
            or conversation.appended_with_ocr_anchors(record['before'],after))
            and text==message.body and confidence>=.99)
        receipt=dict(confirmed=confirmed,simulated=False,outbox_id=message.outbox_id,binding_id=message.binding_id,
            group_key=message.group_key,student_key=message.student_key,body_hash=message.body_hash,
            transport='NATIVE_GROUP_WIN32_BACKGROUND',evidence=str(path),server_receipt=False,
            verification_method='UNIQUE_APPENDED_OWN_BUBBLE_EXACT_OCR_EMPTY_EDITOR',
            host_focus_activation=False,global_pointer_input=False,clipboard_accessed=False)
        if confirmed:receipt['confirmed_at']=record.get('confirmed_at') or now()
        record.update(state='UI_CONFIRMED' if confirmed else 'SUBMISSION_UNCONFIRMED',after=after,receipt=receipt)
        if confirmed:record['confirmed_at']=receipt['confirmed_at']
        self._save(path,record)
        return receipt
