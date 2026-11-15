"""Durable collector event -> original queue; native intent uses local Qwen.

Task resolution is a separate business operation. History resolution disables
all outbox creation inside Helpdesk, including ACK and clarification messages.
"""
from dataclasses import replace, asdict, fields
from contextlib import nullcontext
from hashlib import sha256
import json
import re
from pathlib import Path
from .service import Helpdesk, Incoming, Outcome
from .storage import encode, now
from .message_sources import NormalizedMessage


SHARED_ACK = 'COLLECTOR_SAME_QUESTION_ACK_SHARED'


def _ack_source_digest(origin):
    return sha256(encode({key:value for key,value in origin['source'].items()
        if key not in ('updated_at','processed_at','answered_at')}).encode()).hexdigest()


def shared_ack(store, message_id):
    """Read the original ACK, without fabricating a second delivery receipt."""
    from .source_media_packet import shared_ack as media_shared_ack
    media=media_shared_ack(store,message_id)
    if media is not None:return media
    records=[json.loads(row[0]) for row in store.all('SELECT details FROM audit WHERE event=?', (SHARED_ACK,))
             if json.loads(row[0]).get('message_id')==message_id]
    if not records:
        return None
    if len(records)!=1:
        raise ValueError('SHARED_ACK_AMBIGUOUS')
    saved=records[0]
    from .collector_storage import CollectorStore
    collector=CollectorStore.__new__(CollectorStore)
    collector.path=str(Path(saved['collector_path']).resolve(strict=True))
    origins=[CollectorDispatcher.read_verified_received(collector,store,saved[key])
             for key in ('task_id','primary_task_id')]
    child, primary=(origin['message'] for origin in origins)
    ack=store.one('SELECT * FROM outbox WHERE id=?',(saved['primary_outbox_id'],))
    own=store.one('SELECT * FROM outbox WHERE id=?',(saved['outbox_id'],))
    if (saved.get('source_sha256')!=_ack_source_digest(origins[0])
            or saved.get('primary_source_sha256')!=_ack_source_digest(origins[1])
            or child['id']!=message_id or child['binding_id']!=primary['binding_id']
            or not child['question_id'] or child['question_id']!=primary['question_id']
            or child['intent'] not in ('FOLLOWUP','SUPPLEMENT')
            or child['id']==primary['id'] or not own or own['message_id']!=child['id']
            or own['binding_id']!=child['binding_id'] or own['purpose']!='ACK'
            or own['state']!='CANCELLED' or own['last_error']!='SHARED_QUESTION_ACK'
            or not ack or ack['message_id']!=primary['id'] or ack['binding_id']!=child['binding_id']
            or ack['purpose']!='ACK' or ack['body']!='收到'
            or ack['state'] not in ('PENDING','SENDING','SEND_UNKNOWN','SENT_UI_CONFIRMED','FAILED')):
        raise ValueError('SHARED_ACK_RELATION_CHANGED')
    return ack


def ack_room_scope(names):
    """Optional exact-name narrowing; never substitutes for verified room IDs."""
    if names is None:
        return None
    if (not isinstance(names, (list, tuple, frozenset)) or
            any(not isinstance(n, str) or not n.strip() or "\n" in n or "\r" in n for n in names)):
        raise ValueError("ack_room_names must be a list of exact nonempty names")
    return frozenset(names)


class HistoryHelpdesk(Helpdesk):
    def _outbox(self, *args, **kwargs):
        self._audit("BACKFILL_REPLY_SUPPRESSED", details={"message_id": args[0], "purpose": args[2]})
        return None


class CollectorDispatcher:
    NATIVE_TEST_ADMISSION = 'NATIVE_GUI_TEST_SOURCE_AUTHORIZED'
    PERSONAL_TEST_ADMISSION = 'PERSONAL_TEST_SOURCE_AUTHORIZED'
    PERSONAL_AUTO_ADMISSION = 'PERSONAL_SOURCE_AUTOMATION_AUTHORIZED'
    WECOM_SOURCE_BINDING = 'PERSONAL_SOURCE_WECOM_SAME_NAME_BOUND'

    def __init__(self, collector_store, business_store, *, processing_mode="ACK_ONLY",
                 question_detector=None, self_sender_ids=(), teacher_sender_ids=(), ack_room_names=None):
        if processing_mode not in {"ACK_ONLY", "CASE_RESOLUTION"}:
            raise ValueError("processing_mode must be ACK_ONLY or CASE_RESOLUTION")
        self.ack_room_names = ack_room_scope(ack_room_names)
        self.collector = collector_store
        self.business = business_store
        self.processing_mode = processing_mode
        self.question_detector = question_detector or self._native_question_request
        self.self_sender_ids = frozenset(self_sender_ids)
        self.teacher_sender_ids = frozenset(teacher_sender_ids)
        with self.business.transaction():
            self.business.execute('''CREATE TABLE IF NOT EXISTS collector_answer_tasks(
                id TEXT PRIMARY KEY, collector_message_id TEXT NOT NULL UNIQUE,
                mode TEXT NOT NULL, state TEXT NOT NULL, incoming_json TEXT,
                reason TEXT, business_message_id TEXT, created_at TEXT NOT NULL,
                resolved_at TEXT, decision_json TEXT)''')

    @staticmethod
    def _question_request(message):
        """Conservative provisional rule; verified student images count as requests."""
        if message.message_type == "image":
            return True
        if message.message_type != "text":
            return False
        text = message.normalized_text or message.raw_content
        return bool(re.search(r"(?:请问|求解|求讲解|帮我(?:看|讲|解)|怎么(?:做|解|选|理解|定位)|没看懂|还是不懂|不理解|不明白|为什么|为何|哪(?:个|项).*对|这(?:道)?题.*(?:不会|不懂)|老师.*(?:讲|解答|看一下))", text)
                    or re.search(r"(?:这(?:道)?题|第\s*\d+\s*(?:题|问)|选项).*(?:是否|能否|能不能|可不可以|能选|可以选|对吗|正确吗)", text, re.S)
                    or re.search(r"(?:第\s*)?\d{1,3}\s*(?:题|空).*(?:不理解|不懂|没懂|有.*问题|应该|怎么|如何|我认为|我觉得)",text,re.S)
                    or re.search(r"(?:主旨|闭环|解题方法|定位方法).*(?:吗|？|\?)",text,re.S))

    def _native_question_request(self,message):
        """The configured native groups use Qwen, not the legacy word filter."""
        from .runtime_paths import workspace_root
        root=workspace_root()
        if message.source_type=='windows_gui' and (root/'data/private/production/dispatcher.local.json').is_file():
            from .native_group_scope import group_for
            if group_for(message,root):
                from .student_intent import classify
                from .personal_answer_intake import context_candidates
                binding=self._source_binding(message)
                identity=message.source_message_id or message.message_id
                task_id=sha256((message.source_type+':'+identity).encode()).hexdigest()
                decision=classify(root,self.business,task_id,
                    words=(message.normalized_text or message.raw_content) if message.message_type=='text' else '',
                    message_type=message.message_type,image_count=int(message.message_type=='image'),
                    candidates=context_candidates(self.business,binding['id']))
                return decision['category']<=6
        return self._question_request(message)

    @staticmethod
    def _original_digest(message):
        values = asdict(message)
        for key in ('updated_at', 'processed_at', 'answered_at'):
            values.pop(key, None)
        return sha256(encode(values).encode()).hexdigest()

    def _source_binding(self,message):
        """Personal source IDs stay separate from the authorized WeCom route."""
        raw=message.raw_payload
        if message.source_type=='windows_gui' and (message.source_confidence!='high' or raw.get('identity_verified') is not True):
            return None
        if message.source_type=='personal_wechat_local' and isinstance(raw,dict):
            routes=[]
            for row in self.business.all('SELECT details FROM audit WHERE event=?',(self.WECOM_SOURCE_BINDING,)):
                route=json.loads(row[0])
                if (route.get('source_room_id')==message.room_id and route.get('source_sender_id')==message.sender_id
                        and route.get('source_account_id')==raw.get('account_id')):
                    routes.append(route)
            if routes:
                if (len(routes)!=1 or routes[0].get('target_platform')!='wecom'
                        or routes[0].get('source_group_name')!=message.room_name
                        or ''.join(routes[0].get('target_group_name','').split())!=''.join(message.room_name.split())):
                    raise ValueError('SAME_NAME_WECOM_ROUTE_CHANGED_OR_AMBIGUOUS')
                route=routes[0]
                return self.business.one('SELECT * FROM bindings WHERE id=? AND group_key=? AND student_key=? AND verified=1',
                    (route['binding_id'],route['target_group_key'],message.sender_id))
        existing=self.business.one('SELECT * FROM bindings WHERE group_key=? AND student_key=? AND verified=1',
                                 (message.room_id,message.sender_id))
        if existing:return existing
        if message.source_type=='windows_gui':
            from .native_group_scope import ensure_binding
            return ensure_binding(self.business,message)
        return None

    def bind_same_name_wecom(self,message_id,*,target_group_name,reviewer,evidence):
        """Record the user's same-name routing rule; no UI or send permission.

        Student/source IDs and raw records remain unchanged. An unused personal
        binding can be corrected in place only after its Outbox is cancelled.
        Frozen question or actual-delivery history is never retargeted.
        """
        from .personal_wechat_source import digest
        from .wecom_tools import classify_names
        source=self.collector.get_message(message_id)
        if not source:raise ValueError('ORIGINAL_PERSONAL_SOURCE_REQUIRED')
        raw=json.loads(source['raw_payload'])
        if (source['source_type']!='personal_wechat_local' or not isinstance(target_group_name,str)
                or not target_group_name.strip() or ''.join(target_group_name.split())!=''.join(source['room_name'].split())
                or raw.get('identity_verified') is not True or raw.get('is_self') is True
                or source['source_confidence']!='high'
                or source['room_id']!='personal-wechat-room:'+digest([raw.get('account_id'),raw.get('room_username')])
                or not isinstance(reviewer,str) or not reviewer.strip() or not isinstance(evidence,str) or not evidence.strip()):
            raise ValueError('EXPLICIT_SAME_NAME_WECOM_ROUTE_REQUIRED')
        target=classify_names(target_group_name,source['sender_display_name'] or source['sender_id'])['group_key']
        with self.business.transaction():
            previous=[json.loads(row[0]) for row in self.business.all('SELECT details FROM audit WHERE event=?',
                (self.WECOM_SOURCE_BINDING,)) if json.loads(row[0]).get('source_room_id')==source['room_id']
                and json.loads(row[0]).get('source_sender_id')==source['sender_id']]
            if previous:
                if (len(previous)!=1 or previous[0].get('target_group_key')!=target
                        or previous[0].get('target_platform')!='wecom'
                        or previous[0].get('source_account_id')!=raw['account_id']
                        or previous[0].get('source_group_name')!=source['room_name']
                        or ''.join(previous[0].get('target_group_name','').split())!=''.join(target_group_name.split())):
                    raise ValueError('SAME_NAME_WECOM_ROUTE_CHANGED_OR_AMBIGUOUS')
                bound=self.business.one('SELECT * FROM bindings WHERE id=? AND group_key=? AND student_key=? AND verified=1',
                    (previous[0]['binding_id'],target,source['sender_id']))
                if not bound:
                    raise ValueError('WECOM_BINDING_REQUIRES_REVIEW')
                return previous[0]['binding_id']
            old=self.business.one('SELECT * FROM bindings WHERE group_key=? AND student_key=?',
                                  (source['room_id'],source['sender_id']))
            existing=self.business.one('SELECT * FROM bindings WHERE group_key=? AND student_key=?',
                                       (target,source['sender_id']))
            if old:
                if (existing or self.business.one('SELECT id FROM cases WHERE binding_id=?',(old['id'],))
                        or self.business.one("SELECT id FROM outbox WHERE binding_id=? AND state!='CANCELLED'",(old['id'],))):
                    raise ValueError('EXISTING_SOURCE_BINDING_CANNOT_BE_RETARGETED')
                binding_id=old['id']
                self.business.execute('UPDATE bindings SET group_key=? WHERE id=?',(target,binding_id))
            elif existing:
                if not existing['verified']:raise ValueError('WECOM_BINDING_REQUIRES_REVIEW')
                binding_id=existing['id']
            else:
                from .domain import new_id
                binding_id=new_id()
                self.business.execute('INSERT INTO bindings VALUES(?,?,?,?,1)',
                    (binding_id,target,source['sender_id'],source['sender_display_name'] or source['sender_id']))
            route=dict(binding_id=binding_id,source_room_id=source['room_id'],source_sender_id=source['sender_id'],
                source_account_id=raw['account_id'],source_group_name=source['room_name'],
                target_platform='wecom',target_group_key=target,target_group_name=target_group_name,
                reviewer=reviewer,evidence=evidence,verification='OPERATOR_AUTHORIZED_SAME_NAME_ROUTE_UI_STILL_REQUIRED')
            self.business.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                                  (self.WECOM_SOURCE_BINDING,encode(route),now()))
            return binding_id

    def _personal_test_permit(self, message):
        """A persisted, message-specific operator admission; never a send permit."""
        from .personal_wechat_source import digest
        matches = [json.loads(row[0]) for row in self.business.all(
            'SELECT details FROM audit WHERE event=?', (self.PERSONAL_TEST_ADMISSION,))
            if json.loads(row[0]).get('message_id') == message.message_id]
        if not matches:
            return None
        raw = message.raw_payload
        permit = matches[0]
        if (len(matches) != 1 or not isinstance(raw, dict)
                or raw.get('is_test_data') is not True or message.room_name != '测试'
                or raw.get('account_id') != permit.get('account_id')
                or raw.get('room_username') != permit.get('room_id')
                or message.room_id != 'personal-wechat-room:' + digest([permit.get('account_id'), permit.get('room_id')])
                or permit.get('source_sha256') != self._original_digest(message)):
            raise ValueError('PERSONAL_TEST_SOURCE_ADMISSION_CHANGED')
        return permit

    def _native_test_permit(self,message):
        rows=[json.loads(r[0]) for r in self.business.all('SELECT details FROM audit WHERE event=?',(self.NATIVE_TEST_ADMISSION,))
              if json.loads(r[0]).get('message_id')==message.message_id]
        if not rows:return None
        raw=message.raw_payload;permit=rows[0]
        binding=self._source_binding(message)
        if (len(rows)!=1 or message.source_type!='windows_gui' or message.room_name!='测试'
                or raw.get('is_test_data') is not True or raw.get('is_self') is True
                or raw.get('observation',{}).get('backend')!='WIN32_PRINTWINDOW_NATIVE_HISTORY'
                or permit.get('source_sha256')!=self._original_digest(message)
                or not binding or binding['id']!=permit.get('binding_id')
                or binding['group_key']!=permit.get('group_key') or message.sender_id!=permit.get('student_key')):
            raise ValueError('NATIVE_TEST_SOURCE_ADMISSION_CHANGED')
        return permit

    def admit_native_test(self,message_id,*,reviewer,evidence):
        """An exact authorized test message, preserving its actual historical clock.

        Live activation and event policy are not rewritten or backdated. This
        narrowly audited exception never applies to other history or groups.
        """
        if not isinstance(reviewer,str) or not reviewer.strip() or not isinstance(evidence,str) or not evidence.strip():
            raise ValueError('EXPLICIT_NATIVE_TEST_MESSAGE_AUTHORIZATION_REQUIRED')
        with self.collector.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM messages WHERE message_id=?',(message_id,)).fetchone()
            events=db.execute('SELECT mode FROM events WHERE message_id=?',(message_id,)).fetchall()
            if not row or len(events)!=1 or events[0]['mode']!='LIVE' or db.execute('SELECT 1 FROM message_conflicts WHERE message_id=?',(message_id,)).fetchone():
                raise ValueError('ORIGINAL_CONFLICT_FREE_NATIVE_LIVE_RECORD_REQUIRED')
            values=dict(row)
            for key in ('raw_payload','sent_at_raw'):values[key]=json.loads(values[key])
            message=NormalizedMessage(**{f.name:values[f.name] for f in fields(NormalizedMessage)})
            raw=message.raw_payload;binding=self._source_binding(message)
            if (message.source_type!='windows_gui' or message.room_name!='测试' or raw.get('is_test_data') is not True
                    or raw.get('is_self') is True or raw.get('sender_role')!='student'
                    or raw.get('identity_verified') is not True or message.source_confidence!='high'
                    or message.time_confidence!='high' or message.parse_status!='parsed' or not binding):
                raise ValueError('VERIFIED_NATIVE_TEST_STUDENT_AND_TARGET_REQUIRED')
            from .wecom_native_history import validate_observation
            from .runtime_paths import workspace_root
            validate_observation(dict(room_id=message.room_id,room_name=message.room_name,
                evidence=raw['observation'],messages=[raw['item']]),workspace_root())
            with self.business.transaction():
                permit=self._native_test_permit(message)
                if permit is None:
                    self.business.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                        (self.NATIVE_TEST_ADMISSION,encode(dict(message_id=message_id,binding_id=binding['id'],
                            group_key=message.room_id,student_key=message.sender_id,
                            source_sha256=self._original_digest(message),reviewer=reviewer,evidence=evidence,
                            original_time_unchanged=True,activation_unchanged=True,formal_statistics_eligible=False)),now()))
                return self._enqueue_ack_only(message,'LIVE',True)

    def _personal_source_permit(self,message):
        test=self._personal_test_permit(message)
        if test:return test
        permits=[json.loads(row[0]) for row in self.business.all('SELECT details FROM audit WHERE event=?',
                 (self.PERSONAL_AUTO_ADMISSION,)) if json.loads(row[0]).get('message_id')==message.message_id]
        if not permits:return None
        raw=message.raw_payload;permit=permits[0]
        if (len(permits)!=1 or not isinstance(raw,dict)
                or raw.get('account_id')!=permit.get('account_id')
                or raw.get('room_username')!=permit.get('room_id')
                or permit.get('source_sha256')!=self._original_digest(message)
                or message.room_name!=permit.get('group_name')
                or permit.get('target_platform')!='wecom'):
            raise ValueError('PERSONAL_AUTOMATION_SOURCE_CHANGED')
        return permit

    def _eligible_personal_student(self,message,account_id):
        raw=message.raw_payload
        return (raw.get('is_self') is not True and raw.get('sender_username')!=account_id
            and not str(raw.get('sender_username','')).endswith('@openim')
            and message.sender_id not in self.self_sender_ids|self.teacher_sender_ids
            and str(raw.get('sender_role',raw.get('role',''))).lower() not in {'teacher','staff','老师','教师'}
            and bool(message.sender_display_name)
            and not re.search(r'老师|教师|助教|班主任|客服',message.sender_display_name))

    def admit_personal_automatic(self,message_id,*,scope,reviewer,evidence):
        """Explicit group authorization over a fresh original event, never raw promotion."""
        from datetime import datetime,timezone
        from .performance_rules import timestamp
        from .personal_wechat_source import digest
        with self.collector.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM messages WHERE message_id=?',(message_id,)).fetchone()
            event=db.execute('SELECT mode FROM events WHERE message_id=?',(message_id,)).fetchall()
            if not row or len(event)!=1 or event[0]['mode']!='LIVE':raise ValueError('ORIGINAL_LIVE_EVENT_REQUIRED')
            if db.execute('SELECT 1 FROM message_conflicts WHERE message_id=?',(message_id,)).fetchone():
                raise ValueError('SOURCE_CONFLICT')
            values=dict(row)
            for key in ('raw_payload','sent_at_raw'):values[key]=json.loads(values[key])
            message=NormalizedMessage(**{f.name:values[f.name] for f in fields(NormalizedMessage)})
            raw=message.raw_payload
            target=scope['rooms'].get(raw.get('room_username'))
            if (message.source_type!='personal_wechat_local' or raw.get('account_id')!=scope['account_id']
                    or target!=message.room_name or raw.get('identity_verified') is not True
                    or not self._eligible_personal_student(message,scope['account_id'])
                    or message.source_confidence!='high' or message.time_confidence!='high'
                    or message.parse_status!='parsed' or not message.sent_at_utc
                    or message.room_id!='personal-wechat-room:'+digest([scope['account_id'],raw.get('room_username')])
                    or timestamp(message.sent_at_utc)<timestamp(scope['activated_at'])
                    or (datetime.now(timezone.utc)-timestamp(message.sent_at_utc)).total_seconds() < 0
                    or not self._source_binding(message)):
                raise ValueError('FRESH_AUTHORIZED_STUDENT_QUESTION_REQUIRED')
            if self.question_detector(message) is not True:raise ValueError('NO_QUESTION_REQUEST')
            if self._source_binding(message)['group_key']==message.room_id:raise ValueError('WECOM_ROUTE_REQUIRED')
            with self.business.transaction():
                if not self._personal_source_permit(message):
                    self.business.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                        (self.PERSONAL_AUTO_ADMISSION,encode(dict(message_id=message.message_id,
                            account_id=scope['account_id'],room_id=raw['room_username'],group_name=message.room_name,
                            target_platform='wecom',source_sha256=self._original_digest(message),
                            reviewer=reviewer,evidence=evidence)),now()))
                return self._enqueue_ack_only(message,'LIVE',True)

    def admit_personal_test(self, message_id, recipient, *, reviewer, evidence):
        """Admit one explicitly selected LIVE test source into the original queue.

        Does not change collector events, import history as LIVE, infer intent,
        confirm an ACK, operate a desktop or authorize an answer draft.
        """
        from .test_routing import PersonalWeChatTestRecipient
        from .personal_wechat_source import digest
        if (not isinstance(recipient, PersonalWeChatTestRecipient)
                or not isinstance(reviewer, str) or not reviewer.strip()
                or not isinstance(evidence, str) or not evidence.strip()):
            raise ValueError('EXPLICIT_PERSONAL_TEST_ADMISSION_REQUIRED')
        with self.collector.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM messages WHERE message_id=?', (message_id,)).fetchone()
            events = db.execute('SELECT mode FROM events WHERE message_id=?', (message_id,)).fetchall()
            if not row or len(events) != 1 or events[0]['mode'] != 'LIVE':
                raise ValueError('PERSONAL_TEST_REQUIRES_ORIGINAL_LIVE_EVENT')
            if db.execute('SELECT 1 FROM message_conflicts WHERE message_id=?', (message_id,)).fetchone():
                raise ValueError('Collector source conflict or missing original message')
            values = dict(row)
            for key in ('raw_payload', 'sent_at_raw'):
                values[key] = json.loads(values[key])
            message = NormalizedMessage(**{f.name: values[f.name] for f in fields(NormalizedMessage)})
            raw = message.raw_payload
            if (message.source_type != 'personal_wechat_local' or message.room_name != '测试'
                    or raw.get('is_test_data') is not True
                    or raw.get('account_id') != recipient.account_id or raw.get('room_username') != recipient.room_id
                    or message.room_id != 'personal-wechat-room:' + digest([recipient.account_id, recipient.room_id])
                    or raw.get('identity_verified') is not True or raw.get('is_self') is True
                    or raw.get('sender_username') == recipient.account_id
                    or message.sender_id in self.self_sender_ids | self.teacher_sender_ids
                    or str(raw.get('sender_role', raw.get('role', ''))).lower() in {'teacher','staff','老师','教师'}
                    or message.source_confidence != 'high' or message.time_confidence != 'high'
                    or not message.sent_at_local or message.parse_status != 'parsed'
                    or not self._source_binding(message)):
                raise ValueError('PERSONAL_TEST_VERIFIED_STUDENT_SOURCE_REQUIRED')
            routed_binding=self._source_binding(message)
            if routed_binding['group_key']==message.room_id:
                raise ValueError('SAME_NAME_WECOM_ROUTE_REQUIRED_BEFORE_ACK')
            with self.business.transaction():
                permit = self._personal_test_permit(message)
                if permit is None:
                    self.business.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                        (self.PERSONAL_TEST_ADMISSION, encode(dict(message_id=message.message_id,
                            account_id=recipient.account_id, room_id=recipient.room_id,
                            source_sha256=self._original_digest(message), reviewer=reviewer, evidence=evidence,
                            target_evidence=recipient.frozen_evidence(), formal_statistics_eligible=False)), now()))
                return self._enqueue_ack_only(message, 'LIVE', True)

    @staticmethod
    def source_attachments(message, *, promotion=False):
        """Retain collector metadata; expose only a locally verified original media file."""
        def value(key):
            return message[key] if hasattr(message, "keys") else getattr(message, key)
        raw=value('raw_payload')
        if isinstance(raw,str):raw=json.loads(raw)
        if (value('source_type')=='windows_gui' and isinstance(raw,dict)
                and (raw.get('observation') or {}).get('backend')=='WIN32_PRINTWINDOW_NATIVE_HISTORY'):
            candidates=raw.get('item',{}).get('image_candidates',[])
            if candidates:
                from .runtime_paths import workspace_root
                approved=(workspace_root()/'data/private/production/attachments').resolve(strict=True)
                if not isinstance(candidates,list) or not 1<=len(candidates)<=4:
                    raise ValueError('NATIVE_CACHE_CANDIDATE_SET_INVALID')
                result=[]
                for item in candidates:
                    path=Path(item['path']).resolve(strict=True)
                    if (not path.is_relative_to(approved) or not path.is_file() or path.stat().st_size>25_000_000
                            or sha256(path.read_bytes()).hexdigest()!=item['sha256']
                            or item.get('source_position')!=value('media_id')
                            or item.get('original_archive_verified') is not False):
                        raise ValueError('NATIVE_CACHE_IMAGE_OR_SOURCE_CHANGED')
                    result.append(dict(item,media_id=value('media_id'),
                        **{'collector_message_id' if promotion else 'message_id':value('message_id')}))
                return result
        if not value("media_id") and not value("local_media_path"):
            return []
        item = {"media_id": value("media_id"), "local_path": value("local_media_path"),
                "collector_message_id" if promotion else "message_id": value("message_id")}
        path, digest = value("local_media_path"), value("media_hash")
        if path and digest:
            file = Path(path)
            try:
                if file.is_file() and file.stat().st_size <= 25_000_000 and sha256(file.read_bytes()).hexdigest() == digest:
                    item.update(path=str(file.resolve()), sha256=digest,
                                provenance="collector original media: " + value("message_id"))
            except OSError:
                pass  # ACK does not imply that the question image is ready to teach.
        return [item]

    def _source_attachments(self,message,*,promotion=False):
        attachments=self.source_attachments(message,promotion=promotion)
        source_type=message['source_type'] if hasattr(message,'keys') else message.source_type
        if source_type=='windows_gui':
            from .native_media import attachments as native_attachments
            from .runtime_paths import workspace_root
            mid=message['message_id'] if hasattr(message,'keys') else message.message_id
            row=self.collector.get_message(mid)
            saved=native_attachments(workspace_root(),self.collector,row) if row else []
            if saved:return [dict(item,media_id=row['media_id'],
                **{'collector_message_id' if promotion else 'message_id':mid}) for item in saved]
            return attachments
        if source_type!='personal_wechat_local':return attachments
        mid=message['message_id'] if hasattr(message,'keys') else message.message_id
        row=self.collector.get_message(mid)
        if not row:return attachments
        from .personal_media import client_attachment
        saved=client_attachment(self.collector,row)
        if saved:
            item=attachments[0] if attachments else {'media_id':mid,'local_path':None,
                'collector_message_id' if promotion else 'message_id':mid}
            return [{**item,**saved}]
        return attachments

    def refresh_received_media(self,task_id):
        """Enrich only an unresolved receipt; do not rewrite source or ACK facts."""
        with self.business.transaction():
            task=self.business.one('SELECT * FROM collector_answer_tasks WHERE id=?',(task_id,))
            if not task or task['state'] not in ('ACK_QUEUED','WAITING_MEDIA') or task['incoming_json']:return
            message=self.business.one('SELECT * FROM messages WHERE id=?',(task['business_message_id'],))
            with self.collector.connect() as db:
                source=self._checked_source(db,task,self._receipt_transport(message),promotion=True)
            attachments=self._source_attachments(source,promotion=True)
            if (task['state']=='WAITING_MEDIA' and source['message_type']=='image' and attachments
                    and all(a.get('path') and a.get('sha256') for a in attachments)):
                self.business.execute("UPDATE collector_answer_tasks SET state='ACK_QUEUED',reason=NULL WHERE id=?",(task_id,))
                self.business.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                    ('PERSONAL_SOURCE_MEDIA_READY',encode(dict(collector_task_id=task_id,
                        attachment_sha256=[a['sha256'] for a in attachments],original_ack_unchanged=True)),now()))
            if json.loads(message['attachments'])==attachments:return
            self.business.execute('UPDATE messages SET attachments=? WHERE id=?',(encode(attachments),message['id']))
            self.business.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                ('PERSONAL_SOURCE_MEDIA_ATTACHED',encode(dict(message_id=message['id'],collector_task_id=task_id,
                    old_sha256=sha256(message['attachments'].encode()).hexdigest(),attachments=attachments)),now()))

    def _enqueue_ack_only(self, message, mode, auto_reply_allowed):
        identity = message.source_message_id or message.message_id
        task_id = sha256((message.source_type + ":" + identity).encode()).hexdigest()
        binding = self._source_binding(message)
        raw = message.raw_payload if isinstance(message.raw_payload, dict) else {}
        role = str(raw.get("sender_role", raw.get("role", ""))).lower()
        reason = None
        personal_test = self._personal_source_permit(message) if message.source_type == 'personal_wechat_local' else None
        native_test = self._native_test_permit(message) if message.source_type=='windows_gui' else None
        if not auto_reply_allowed and message.source_type=='windows_gui' and not native_test and binding:
            from .native_group_scope import selected_permit
            native_test=selected_permit(self.business,message)
        if message.source_type == 'personal_wechat_local' and not personal_test:
            reason = 'PERSONAL_WECHAT_READ_ONLY_PROTOTYPE'
        elif str(mode) != "LIVE":
            reason = "BACKFILL_ACK_FORBIDDEN"
        elif self.ack_room_names is not None and message.room_name not in self.ack_room_names:
            reason = "GROUP_OUTSIDE_ACK_SCOPE"
        elif message.sender_id in self.self_sender_ids or raw.get("is_self") is True:
            reason = "SELF_MESSAGE_ACK_FORBIDDEN"
        elif message.sender_id in self.teacher_sender_ids or role in {"teacher", "staff", "老师", "教师"}:
            reason = "TEACHER_MESSAGE_ACK_FORBIDDEN"
        elif not binding or message.source_confidence != "high" or (message.source_type == "windows_gui" and raw.get("identity_verified") is not True):
            reason = "STUDENT_IDENTITY_REQUIRES_REVIEW"
        elif message.time_confidence != "high" or not message.sent_at_local:
            reason = "ORIGINAL_TIME_REQUIRES_REVIEW_ACK_HELD"
        elif (not auto_reply_allowed and not native_test) or message.parse_status != "parsed":
            reason = "EVENT_POLICY_OR_CONFLICT_FORBIDS_ACK"
        elif self.question_detector(message) is not True:
            from .student_intent import saved
            decision=saved(self.business,task_id)
            reason = 'LOCAL_INTENT_NONQUESTION' if decision and decision['category']>=7 else 'NO_VERIFIED_QUESTION_REQUEST'
        state = 'IGNORED' if reason=='LOCAL_INTENT_NONQUESTION' else "ACK_QUEUED" if reason is None else "ACK_HELD"
        with self.business.transaction() if not self.business.connection.in_transaction else nullcontext():
            existing_task = self.business.one("SELECT * FROM collector_answer_tasks WHERE id=?", (task_id,))
            promote = bool(existing_task and personal_test and existing_task['mode'] == 'LIVE'
                           and existing_task['state'] == 'ACK_HELD'
                           and existing_task['reason'] == 'PERSONAL_WECHAT_READ_ONLY_PROTOTYPE')
            if existing_task and not promote:
                return task_id
            mid = None
            if reason is None:
                source = "collector:" + message.source_type
                existing = self.business.one("SELECT id FROM messages WHERE binding_id=? AND source=? AND platform_id=?",
                                             (binding["id"], source, identity))
                mid = existing["id"] if existing else sha256(("ack-message:" + message.source_type + ":" + identity).encode()).hexdigest()
                attachments = self._source_attachments(message, promotion=True)
                evidence = {"source": "operator_verified_original" if message.source_type in ("windows_gui", "personal_wechat_local") else "wecom_original",
                    "message_locator": identity, "evidence": {"collector_message_id": message.message_id,
                    "sent_at_raw": message.sent_at_raw,
                    **({'is_test_data':True} if raw.get('is_test_data') is True else {}),
                    **({'actual_source': 'personal_wechat_local', 'is_test_data': raw.get('is_test_data') is True} if personal_test else {})}}
                if not existing:
                    self.business.execute('''INSERT INTO messages(id,binding_id,source,platform_id,observed_at,
                        raw_text,attachments,fingerprint,intent,status,created_at,source_sent_at,source_time_evidence)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''', (mid, binding["id"], source, identity, message.ingested_at,
                        message.normalized_text or message.raw_content, encode(attachments),
                        sha256(encode([message.raw_content, attachments]).encode()).hexdigest(),
                        "UNKNOWN", "ACK_ONLY", now(), message.sent_at_local, encode(evidence)))
                if not self.business.one("SELECT id FROM outbox WHERE idempotency_key=?", (mid + ":ACK",)):
                    Helpdesk(self.business)._outbox(mid, binding["id"], "ACK", "收到")
                self.business.execute("INSERT INTO audit(event,details,created_at) VALUES(?,?,?)",
                    ("COLLECTOR_ACK_ONLY_QUEUED", encode({"collector_message_id": message.message_id, "business_message_id": mid}), now()))
            if promote:
                self.business.execute('UPDATE collector_answer_tasks SET state=?,reason=?,business_message_id=? WHERE id=?',
                                      (state, reason, mid, task_id))
                return task_id
            self.business.execute('''INSERT INTO collector_answer_tasks
                (id,collector_message_id,mode,state,reason,business_message_id,created_at,decision_json)
                VALUES(?,?,?,?,?,?,?,?)''', (task_id, message.message_id, str(mode), state, reason, mid, now(),
                encode({"processing_mode": "ACK_ONLY", "question_detector": "local_model_or_legacy_transport" if self.question_detector == self._native_question_request else "injected", "reason": reason})))
        return task_id

    def enqueue(self, message, mode, *, auto_reply_allowed=True):
        if self.processing_mode == "ACK_ONLY":
            return self._enqueue_ack_only(message, mode, auto_reply_allowed)
        identity = message.source_message_id or message.message_id
        task_id = sha256((message.source_type + ":" + identity).encode()).hexdigest()
        trusted = (message.source_confidence == "high" and message.time_confidence == "high"
                   and bool(message.sent_at_local) and message.parse_status == "parsed")
        if message.source_type == 'personal_wechat_local':
            trusted = False
        if message.source_type == "windows_gui":
            trusted = trusted and message.raw_payload.get("identity_verified") is True
        binding = self.business.one("SELECT * FROM bindings WHERE group_key=? AND student_key=? AND verified=1",
                                    (message.room_id, message.sender_id))
        trusted = trusted and bool(binding)
        if str(mode) == "LIVE" and not auto_reply_allowed:
            trusted = False
        state = ("PENDING_RESOLUTION" if str(mode) == "LIVE" else "HISTORY_ONLY") if trusted else "NEEDS_REVIEW"
        incoming = None
        if trusted:
            incoming = {"binding_id": binding["id"], "text": message.normalized_text or message.raw_content,
                "source": "collector:" + message.source_type, "platform_id": identity,
                "observed_at": message.ingested_at,
                "attachments": self._source_attachments(message), "source_sent_at": message.sent_at_local,
                "source_time_evidence": {"source": "operator_verified_original" if message.source_type == "windows_gui" else "wecom_original",
                    "message_locator": identity, "evidence": {"collector_message_id": message.message_id,
                        "source_type": message.source_type, "sent_at_raw": message.sent_at_raw}}}
        with self.business.transaction():
            self.business.execute('''INSERT OR IGNORE INTO collector_answer_tasks
                (id,collector_message_id,mode,state,incoming_json,reason,created_at)
                VALUES(?,?,?,?,?,?,?)''', (task_id, message.message_id, str(mode), state,
                encode(incoming) if incoming else None, None if trusted else "IDENTITY_OR_TIME_REQUIRES_REVIEW", now()))
        return task_id

    def drain(self, *, limit=1000):
        """Business commit precedes event acknowledgement; replay is idempotent."""
        with self.collector.connect() as db:
            events = db.execute("SELECT * FROM events WHERE processed_at IS NULL ORDER BY created_at,event_id LIMIT ?", (limit,)).fetchall()
        completed = 0
        names = {field.name for field in fields(NormalizedMessage)}
        for event in events:
            try:
                with self.collector.connect() as db:
                    # Keep source policy stable through the short business commit.
                    # A crash after business commit rolls back this acknowledgement;
                    # the next drain sees the existing deterministic business task.
                    db.execute("BEGIN IMMEDIATE")
                    current = db.execute("SELECT * FROM events WHERE event_id=?", (event["event_id"],)).fetchone()
                    if not current or current["processed_at"] is not None:
                        continue
                    values = dict(db.execute("SELECT * FROM messages WHERE message_id=?", (current["message_id"],)).fetchone())
                    values["raw_payload"] = json.loads(values["raw_payload"])
                    values["sent_at_raw"] = json.loads(values["sent_at_raw"])
                    message = NormalizedMessage(**{k: v for k, v in values.items() if k in names})
                    conflict = db.execute("SELECT 1 FROM message_conflicts WHERE message_id=? LIMIT 1", (current["message_id"],)).fetchone()
                    self.enqueue(message, current["mode"], auto_reply_allowed=bool(current["auto_reply_allowed"]) and not conflict)
                    db.execute("UPDATE events SET processed_at=?,last_error=NULL WHERE event_id=?", (now(), event["event_id"]))
                completed += 1
            except Exception as error:
                with self.collector.connect() as db:
                    db.execute("UPDATE events SET last_error=? WHERE event_id=?", (type(error).__name__ + ": " + str(error), event["event_id"]))
                raise
        return completed

    def pending(self):
        return [dict(row) for row in self.business.all("SELECT * FROM collector_answer_tasks WHERE state!='RESOLVED' ORDER BY created_at,id")]

    @staticmethod
    def _receipt_transport(receipt):
        return {"binding_id": receipt["binding_id"], "text": receipt["raw_text"],
            "source": receipt["source"], "platform_id": receipt["platform_id"],
            "observation_id": receipt["observation_id"], "observed_at": receipt["observed_at"],
            "attachments": tuple(json.loads(receipt["attachments"])),
            "source_sent_at": receipt["source_sent_at"],
            "source_time_evidence": json.loads(receipt["source_time_evidence"])}

    def received_incoming(self, task_id, *, intent, **business_fields):
        """Build a reviewer decision using the unchanged original receipt.

        No intent inference, source verification, case creation or desktop action.
        The trusted reviewer supplies only business fields; resolve rechecks the
        collector source and policy. Callers cannot provide sender/time/transport.
        """
        task = self.business.one("SELECT * FROM collector_answer_tasks WHERE id=?", (task_id,))
        receipt = self.business.one("SELECT * FROM messages WHERE id=?", (task["business_message_id"],)) if task else None
        if not task or task["incoming_json"] or task["mode"] != "LIVE" or not receipt:
            raise ValueError("Original ACK_ONLY collector receipt required")
        base = self._receipt_transport(receipt)
        allowed = {field.name for field in fields(Incoming)} - set(base) - {"intent"}
        if set(business_fields) - allowed:
            raise ValueError("Only business decision fields may be supplied")
        return Incoming(**base, intent=intent, **business_fields)

    def _checked_source(self, db, task, base, *, promotion, validate_media=True):
        """Shared source-policy check for resolution and later source review."""
        event = db.execute("SELECT mode,auto_reply_allowed FROM events WHERE message_id=?", (task["collector_message_id"],)).fetchone()
        source_row = db.execute("SELECT * FROM messages WHERE message_id=?", (task["collector_message_id"],)).fetchone()
        conflict = db.execute("SELECT 1 FROM message_conflicts WHERE message_id=? LIMIT 1", (task["collector_message_id"],)).fetchone()
        if conflict or not source_row:
            raise ValueError("Collector source conflict or missing original message")
        personal_test = None
        native_test = None
        personal_message = None
        if source_row['source_type'] == 'personal_wechat_local':
            values = dict(source_row)
            for key in ('raw_payload', 'sent_at_raw'):
                values[key] = json.loads(values[key])
            personal_message=NormalizedMessage(**{f.name: values[f.name] for f in fields(NormalizedMessage)})
            personal_test = self._personal_source_permit(personal_message)
            if not personal_test:
                raise ValueError('PERSONAL_WECHAT_READ_ONLY_PROTOTYPE')
        elif source_row['source_type']=='windows_gui':
            values=dict(source_row)
            for key in ('raw_payload','sent_at_raw'):values[key]=json.loads(values[key])
            native_test=self._native_test_permit(NormalizedMessage(**{f.name:values[f.name] for f in fields(NormalizedMessage)}))
            if not native_test:
                from .native_group_scope import selected_permit
                native_test=selected_permit(self.business,NormalizedMessage(**{f.name:values[f.name] for f in fields(NormalizedMessage)}))
        if self.business.one("SELECT id FROM source_conflicts WHERE message_id=? LIMIT 1", (task["business_message_id"],)):
            raise ValueError("Original receipt has an unresolved source conflict")
        raw = json.loads(source_row["raw_payload"])
        raw = raw if isinstance(raw, dict) else {}
        role = str(raw.get("sender_role", raw.get("role", ""))).lower()
        binding = self.business.one("SELECT * FROM bindings WHERE id=? AND verified=1", (base["binding_id"],))
        routed=self._source_binding(personal_message) if personal_test else None
        same_room=bool(binding and (routed['id']==binding['id'] if routed else source_row['room_id']==binding['group_key']))
        if (not binding or not same_room or source_row["sender_id"] != binding["student_key"]
                or source_row["sender_id"] in self.self_sender_ids or raw.get("is_self") is True
                or source_row["sender_id"] in self.teacher_sender_ids or role in {"teacher", "staff", "老师", "教师"}
                or source_row["source_confidence"] != "high" or source_row["time_confidence"] != "high"
                or source_row["parse_status"] != "parsed"
                or (source_row["source_type"] == "windows_gui" and raw.get("identity_verified") is not True)):
            raise ValueError("Original verified student source required")
        if (base["source"] != "collector:" + source_row["source_type"]
                or base["platform_id"] != (source_row["source_message_id"] or source_row["message_id"])
                or base["text"] != (source_row["normalized_text"] or source_row["raw_content"])
                or base["source_sent_at"] != source_row["sent_at_local"]
                or base["observed_at"] != source_row["ingested_at"]):
            raise ValueError("Original collector transport no longer matches receipt")
        evidence = base["source_time_evidence"]
        if not isinstance(evidence,dict) or not isinstance(evidence.get('evidence'),dict):
            raise ValueError('Original collector time evidence is missing')
        if ((evidence.get('evidence',{}).get('is_test_data') is True) != (raw.get('is_test_data') is True)):
            raise ValueError('Original test scope changed')
        if (not isinstance(evidence, dict) or evidence.get("message_locator") != base["platform_id"]
                or evidence.get("source") != ("operator_verified_original" if source_row["source_type"] in ("windows_gui", "personal_wechat_local") else "wecom_original")
                or not isinstance(evidence.get("evidence"), dict)
                or evidence["evidence"].get("collector_message_id") != task["collector_message_id"]
                or encode(evidence["evidence"].get("sent_at_raw")) != encode(json.loads(source_row["sent_at_raw"]))):
            raise ValueError("Original collector time evidence no longer matches receipt")
        expected_attachments = self._source_attachments(source_row, promotion=promotion)
        packet=json.loads(task['decision_json'] or '{}').get('source_request_context')
        if packet:
            from .personal_answer_intake import verify_request_context
            verify_request_context(self.collector,source_row,packet,business=self.business)
        media_packet=json.loads(task['decision_json'] or '{}').get('source_media_packet')
        if media_packet and validate_media:
            from .source_media_packet import verify
            verify(self.business,self.collector,source_row,media_packet)
        legacy_attachments = [{key: value for key, value in item.items() if key not in {"path", "sha256", "provenance"}}
                              for item in expected_attachments]
        # Old unresolved ACK receipts can lack a later verified media export.
        # The raw metadata remains valid; refresh_received_media adds file proof.
        raw_attachments=self.source_attachments(source_row,promotion=promotion)
        if list(base["attachments"]) not in (expected_attachments, legacy_attachments,raw_attachments):
            raise ValueError("Original collector attachments no longer match receipt")
        if (not event or event["mode"] != task["mode"]
                or (task["mode"] == "LIVE" and not event["auto_reply_allowed"] and not personal_test and not native_test)
                or (personal_test and task['mode'] != 'LIVE')):
            raise ValueError("Event policy forbids automatic reply resolution")
        return source_row

    def verified_received(self, task_id):
        """Read an already linked original receipt; never resolve or write data.

        The caller must have performed trusted case/version resolution. This
        does not infer intent or transform an ACK-only/history record into a case.
        """
        task = self.business.one("SELECT * FROM collector_answer_tasks WHERE id=?", (task_id,))
        if not task or task["mode"] != "LIVE" or task["state"] != "RESOLVED":
            raise ValueError("Resolved LIVE collector receipt required")
        receipt = self.business.one("SELECT * FROM messages WHERE id=?", (task["business_message_id"],))
        if (not receipt or receipt["status"] != "PROCESSED" or not receipt["source"].startswith("collector:")
                or not self.business.one("SELECT id FROM outbox WHERE message_id=? AND binding_id=? AND purpose='ACK'",
                                        (receipt["id"], receipt["binding_id"]))):
            raise ValueError("Linked original receipt and original ACK required")
        with self.collector.connect() as db:
            db.execute("BEGIN")  # WAL snapshot read: no source writer lock or persistent write.
            source = self._checked_source(db, task, self._receipt_transport(receipt), promotion=not task["incoming_json"])
        saved = json.loads(task["decision_json"])
        result = saved.get("result", {})
        turn = self.business.one("SELECT * FROM turns WHERE id=? AND message_id=?", (result.get("turn_id"), receipt["id"]))
        if (not turn or result.get("status") != "LINKED" or result.get("message_id") != receipt["id"]
                or result.get("case_id") != receipt["case_id"] or result.get("question_id") != receipt["question_id"]
                or turn["case_id"] != receipt["case_id"] or turn["question_id"] != receipt["question_id"]):
            raise ValueError("Original receipt resolution no longer matches its turn")
        return {"task": dict(task), "message": dict(receipt), "source": dict(source), "turn": dict(turn)}

    @classmethod
    def read_verified_received(cls, collector, business, task_id, *, self_sender_ids=(), teacher_sender_ids=()):
        """Same verification without constructor schema writes, for read boundaries."""
        reader = cls.__new__(cls)
        reader.collector, reader.business = collector, business
        reader.self_sender_ids, reader.teacher_sender_ids = frozenset(self_sender_ids), frozenset(teacher_sender_ids)
        return reader.verified_received(task_id)

    def resolve(self, task_id, decision: Incoming, *, reviewer, rationale, confidence):
        """Case resolver/reviewer supplies intent/version; transport fields cannot change."""
        if self.processing_mode == "ACK_ONLY":
            raise ValueError("ACK_ONLY disables case resolution and teaching")
        if (not isinstance(decision, Incoming) or not isinstance(reviewer, str) or not reviewer.strip()
                or not isinstance(rationale, str) or not rationale.strip()
                or isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                or not 0 <= confidence <= 1):
            raise ValueError("Persisted resolver decision requires reviewer, rationale and confidence")
        with self.collector.connect() as db:
            # Same lock order as drain: source policy cannot change between this
            # recheck and the short business commit. Never hold it for model/UI work.
            db.execute("BEGIN IMMEDIATE")
            task = self.business.one("SELECT * FROM collector_answer_tasks WHERE id=?", (task_id,))
            if not task or (not task["incoming_json"] and not task["business_message_id"]):
                raise ValueError("Task requires identity/time review before business resolution")
            receipt = self.business.one("SELECT * FROM messages WHERE id=?", (task["business_message_id"],)) if task["business_message_id"] else None
            promotion = not task["incoming_json"] and receipt is not None
            if promotion:
                base = self._receipt_transport(receipt)
                if asdict(replace(decision, **base)) != asdict(decision):
                    raise ValueError("Received source transport fields cannot be replaced")
            else:
                base = json.loads(task["incoming_json"])
            if decision.binding_id != base["binding_id"]:
                raise ValueError("Resolver cannot change student binding")
            self._checked_source(db, task, base, promotion=promotion)
            decision_key = Helpdesk.received_decision_key(decision)
            if task["state"] == "RESOLVED":
                saved = json.loads(task["decision_json"])
                saved_key = saved.get("decision_key") or Helpdesk.received_decision_key(saved["decision"])
                if saved_key != decision_key:
                    raise ValueError("Task already resolved with a different decision; use correction workflow")
                if not promotion:
                    recovered=Outcome(**saved["result"])
                    if recovered.status=='LINKED' and decision.intent in ('FOLLOWUP','SUPPLEMENT'):
                        self._share_pending_ack(task_id,recovered)
                    return recovered
            incoming = replace(decision, text=base["text"], source=base["source"],
                platform_id=base["platform_id"], observation_id=base.get("observation_id"), observed_at=base["observed_at"],
                attachments=tuple(base["attachments"]), source_sent_at=base["source_sent_at"],
                source_time_evidence=base["source_time_evidence"])
            desk = Helpdesk(self.business) if task["mode"] == "LIVE" else HistoryHelpdesk(self.business)
            outcome = (desk.resolve_received_message(receipt["id"], incoming, reviewer=reviewer, rationale=rationale)
                       if promotion else desk.ingest(incoming))
            # Promotion records the exact outcome and decision in its own commit;
            # interruption here recovers that turn, without creating another ACK.
            if task["state"] != "RESOLVED":
                with self.business.transaction():
                    self.business.execute("UPDATE collector_answer_tasks SET state='RESOLVED',business_message_id=?,resolved_at=?,decision_json=? WHERE id=?",
                        (outcome.message_id, now(), encode({"reviewer": reviewer, "rationale": rationale,
                         "confidence": confidence, "decision": asdict(decision),
                         "decision_key": decision_key, "result": asdict(outcome)}), task_id))
            if outcome.status=='LINKED' and incoming.intent in ('FOLLOWUP','SUPPLEMENT'):
                self._share_pending_ack(task_id, outcome)
            db.execute("UPDATE messages SET processed_at=COALESCE(processed_at,?) WHERE message_id=?", (now(), task["collector_message_id"]))
            return outcome

    def _share_pending_ack(self, task_id, outcome):
        """Only a resolved same-question continuation can share an unattempted ACK.

        No time-window guessing, waiting for OCR, new receipt, table or task.
        Atomic with cancellation so the sender cannot dispatch the child midway.
        """
        from .performance_rules import timestamp
        with self.business.transaction():
            own=self.business.one("SELECT * FROM outbox WHERE message_id=? AND purpose='ACK'",(outcome.message_id,))
            if not own or own['state']!='PENDING':
                return
            if self.business.one('SELECT 1 FROM delivery_checks WHERE outbox_id=?',(own['id'],)) or self.business.one(
                    "SELECT 1 FROM audit WHERE outbox_id=? AND event='TASK_SEND_STARTED'",(own['id'],)):
                return
            child_origin=self.verified_received(task_id)
            child=child_origin['message']
            candidates=self.business.all('''SELECT o.*,t.id AS source_task_id FROM outbox o
                JOIN messages m ON m.id=o.message_id JOIN collector_answer_tasks t ON t.business_message_id=m.id
                WHERE o.purpose='ACK' AND o.body='收到' AND o.state='PENDING' AND m.question_id=?
                AND m.binding_id=? AND m.id!=? AND t.state='RESOLVED'
                ORDER BY julianday(m.source_sent_at),m.rowid''',
                (outcome.question_id,child['binding_id'],child['id']))
            for ack in candidates:
                # Never hide an earlier ambiguous submit or a partially attempted ACK.
                if self.business.one('SELECT 1 FROM delivery_checks WHERE outbox_id=?',(ack['id'],)) or self.business.one(
                        "SELECT 1 FROM audit WHERE outbox_id=? AND event='TASK_SEND_STARTED'",(ack['id'],)):
                    continue
                primary_origin=self.verified_received(ack['source_task_id'])
                primary=primary_origin['message']
                if timestamp(primary['source_sent_at'])>timestamp(child['source_sent_at']):
                    continue
                self.business.execute("UPDATE outbox SET state='CANCELLED',last_error='SHARED_QUESTION_ACK' WHERE id=?",(own['id'],))
                self.business.execute('INSERT INTO audit(outbox_id,event,details,created_at) VALUES(?,?,?,?)',
                    (own['id'],SHARED_ACK,encode(dict(message_id=child['id'],outbox_id=own['id'],
                        task_id=task_id,primary_task_id=ack['source_task_id'],primary_outbox_id=ack['id'],
                        source_sha256=_ack_source_digest(child_origin),primary_source_sha256=_ack_source_digest(primary_origin),
                        collector_path=str(Path(self.collector.path).resolve()))),now()))
                return
