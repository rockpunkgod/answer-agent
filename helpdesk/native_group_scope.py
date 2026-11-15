"""Trusted local WeCom group grants, backed by actual native window evidence.

The dispatcher can activate a reviewed scope, never invent groups or student
identities. Source clocks and the original LIVE boundary remain unchanged.
"""
from hashlib import sha256
import json
from pathlib import Path

from .storage import encode,now

BOUND='NATIVE_FORMAL_GROUP_BOUND'
SELECTED='NATIVE_SELECTED_SOURCE_ADMITTED'


def manual_reply_hold(store,row,root):
    """A user-attested manual reply stops duplicates; it never proves completion.

    Time windows identify a conservative hold scope, never a source/send clock.
    Only original readback/registration may later confirm the actual stage.
    """
    path=Path(root)/'data/private/production/manual-reply-holds.json'
    if not path.is_file():return None
    from datetime import datetime
    from .wecom_native_history import checked_file
    value=json.loads(path.read_text(encoding='utf8'))
    if value.get('format_version')!=1 or value.get('confirmed_by')!='user':
        raise ValueError('EXPLICIT_MANUAL_REPLY_ATTESTATION_REQUIRED')
    message=store.one('''SELECT m.*,b.group_key,b.student_key,b.display_name
        FROM messages m JOIN bindings b ON b.id=m.binding_id WHERE m.id=?''',(row['message_id'],))
    if not message or not message['source_sent_at']:return None
    sent=datetime.fromisoformat(message['source_sent_at'])
    for claim in value['claims']:
        if (message['group_key']!=claim['group_key'] or message['display_name']!=claim['student_name']
                or not datetime.fromisoformat(claim['hold_from'])<=sent<datetime.fromisoformat(claim['hold_until'])
                or row['purpose'] not in claim['hold_purposes']):continue
        checked_file(claim['evidence_path'],claim['evidence_sha256'],root)
        return claim
    return None


def scope(root):
    path=Path(root)/'data/private/production/formal-groups.bound.json'
    value=json.loads(path.read_text(encoding='utf8'))
    auth=Path(value['authorization_path']);raw=auth.read_bytes()
    if sha256(raw).hexdigest()!=value['authorization_sha256']:
        raise ValueError('NATIVE_GROUP_AUTHORIZATION_CHANGED')
    authorization=json.loads(raw)
    if value['format_version']!=1 or authorization['authorized_by']!='user' or not authorization['receive_and_answer']:
        raise ValueError('NATIVE_GROUP_SCOPE_REQUIRED')
    if {g['header_name'] for g in value['groups']}!=set(authorization['group_names']):
        raise ValueError('NATIVE_GROUP_SCOPE_CHANGED')
    return value,authorization


def group_for(message,root):
    path=Path(root)/'data/private/production/formal-groups.bound.json'
    if not path.is_file() or message.source_type!='windows_gui':return None
    value,authorization=scope(root)
    matches=[g for g in value['groups'] if g['group_key']==message.room_id and g['header_name']==message.room_name]
    if not matches:return None
    raw=message.raw_payload;recipe=raw.get('observation',{}).get('recipe',{})
    if (len(matches)!=1 or raw.get('identity_verified') is not True or raw.get('is_self') is True
            or raw.get('sender_role')!='student' or message.source_confidence!='high' or message.time_confidence!='high'
            or recipe.get('account_binding_key')!=matches[0]['source_recipe']['account_binding_key']
            or recipe.get('header_hash')!=matches[0]['source_recipe']['header_hash']):
        raise ValueError('NATIVE_GROUP_OR_STUDENT_SOURCE_CHANGED')
    from .wecom_native_history import validate_observation
    validate_observation(dict(room_id=message.room_id,room_name=message.room_name,
        evidence=raw['observation'],messages=[raw['item']]),root)
    return matches[0]


def ensure_binding(store,message):
    from .runtime_paths import workspace_root
    from .wecom_tools import classify_names
    from .domain import new_id
    if not group_for(message,workspace_root()):return None
    classified=classify_names(message.room_name,message.sender_display_name)
    if (classified['group_key'],classified['student_key'])!=(message.room_id,message.sender_id):
        raise ValueError('NATIVE_GROUP_DISPLAY_BINDING_CHANGED')
    existing=store.one('SELECT * FROM bindings WHERE group_key=? AND student_key=?',(message.room_id,message.sender_id))
    if existing:
        if not existing['verified']:raise ValueError('EXISTING_NATIVE_BINDING_NEEDS_REVIEW')
        return existing
    key=new_id()
    store.execute('INSERT INTO bindings VALUES(?,?,?,?,1)',(key,message.room_id,message.sender_id,message.sender_display_name))
    store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
        (BOUND,encode(dict(binding_id=key,group_key=message.room_id,student_key=message.sender_id,
            source_message_id=message.message_id,verification='NATIVE_ACCOUNT_HEADER_SENDER_AND_ORIGINAL_TIME')),now()))
    return store.one('SELECT * FROM bindings WHERE id=?',(key,))


def task_in_scope(store,config,task_id):
    row=store.one('''SELECT b.group_key FROM collector_answer_tasks t JOIN messages m ON m.id=t.business_message_id
        JOIN bindings b ON b.id=m.binding_id WHERE t.id=?''',(task_id,))
    return bool(row and row[0] in config['source_group_keys'])


def selected_permit(store,message):
    from datetime import datetime
    from .runtime_paths import workspace_root
    root=workspace_root()
    if not group_for(message,root):return None
    _,authorization=scope(root)
    selected=[entry for entry in authorization.get('selected_requests',[]) if
        entry['group_name']==message.room_name and entry['student_name']==message.sender_display_name
        and datetime.fromisoformat(entry['sent_at'])==datetime.fromisoformat(message.sent_at_local)
        and entry['message_type']==message.message_type]
    if not selected:return None
    if len(selected)!=1:raise ValueError('EXACT_SELECTED_NATIVE_MESSAGE_REQUIRED')
    from .collector_dispatch import CollectorDispatcher
    proof=dict(message_id=message.message_id,source_sha256=CollectorDispatcher._original_digest(message),
        authorization_sha256=sha256(encode(selected[0]).encode()).hexdigest(),original_time_unchanged=True,
        activation_unchanged=True,formal_statistics_eligible=not message.raw_payload.get('is_test_data'))
    previous=store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.message_id')=?",(SELECTED,message.message_id))
    if previous and (len(previous)!=1 or json.loads(previous[0][0])!=proof):raise ValueError('SELECTED_NATIVE_SOURCE_CHANGED')
    if not previous:store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',(SELECTED,encode(proof),now()))
    return proof


class NativeGroupSource:
    """One original Collector source, round robin over independently pinned rooms."""
    def __init__(self,config):
        from .runtime_paths import workspace_root
        from .wecom_native_history import NativeHistoryReader
        self.root=workspace_root();self.config=config
        self.bound,_=scope(self.root)
        self.source_name=config['source']['name']
        self.groups=self.bound['groups']
        self.first_group=config['source'].get('first_group')
        if self.first_group is not None and sum(g['header_name']==self.first_group for g in self.groups)!=1:
            raise ValueError('FIRST_POLL_GROUP_OUTSIDE_AUTHORIZED_SCOPE')
        self.first_poll=True
        self.readers={g['group_key']:NativeHistoryReader(self.root,dict(g['source_recipe'],continuous_native_month=True),
            defer_media=True) for g in self.groups}
        self.health={'state':'NOT_OBSERVED','groups':{}}

    def fetch_page(self,cursor,mode,page_size):
        from .gui_message_source import GUIMessageSource
        from .message_sources import MessageBatch
        positions=json.loads(cursor) if cursor else dict(format_version=1,next_group=0,positions={})
        if (set(positions)!={'format_version','next_group','positions'} or positions['format_version']!=1
                or not 0<=positions['next_group']<len(self.groups)
                or set(positions['positions'])-{g['group_key'] for g in self.groups}):
            raise ValueError('NATIVE_GROUP_CURSOR_CHANGED')
        index=positions['next_group']
        if self.first_poll and self.first_group is not None:
            index=next(i for i,g in enumerate(self.groups) if g['header_name']==self.first_group)
        self.first_poll=False
        group=self.groups[index];key=group['group_key']
        if not hasattr(self,'backlog_rooms'):self.backlog_rooms=set()
        previous=positions['positions'].get(key)
        try:
            self.readers[key].refresh_history()
            observed=self.readers[key].observe(None if previous=='EMPTY_SELECTED_DATE' else previous)
        except (ValueError,OSError,TimeoutError) as error:
            import re
            reason=str(error)
            if not re.fullmatch('[A-Z][A-Z0-9_]{1,100}',reason):reason=type(error).__name__
            self.health['groups'][group['header_name']]=dict(state='BLOCKED',error_code=reason,last_attempt_at=now())
            from .error_catalog import describe
            self.health['groups'][group['header_name']]['diagnostic']=describe(reason,'receive')
            self.health['state']='DEGRADED'
            # Keep this room's exact position; continue the other bound rooms.
            positions['next_group']=(index+1)%len(self.groups)
            self.backlog_rooms.discard(key)
            return MessageBatch((),encode(positions),bool(self.backlog_rooms))
        adapter=GUIMessageSource(lambda **_:observed,expected_room_id=key,group_display_name=group['header_name'],
            provenance='wecom_win32',attachment_root=self.root/'data/private/production/attachments')
        batch=adapter.fetch_page(previous,mode,page_size)
        positions['positions'][key]=batch.next_cursor;positions['next_group']=(index+1)%len(self.groups)
        self.health['groups'][group['header_name']]=dict(state='OBSERVED',last_success_at=now(),new_messages=len(batch.messages))
        self.health['state']='DEGRADED' if any(v['state']=='BLOCKED' for v in self.health['groups'].values()) else 'OBSERVED'
        progress=bool(batch.messages or observed.get('paging_progress') or batch.next_cursor not in (previous,'EMPTY_SELECTED_DATE'))
        if progress:self.backlog_rooms.add(key)
        else:self.backlog_rooms.discard(key)
        return MessageBatch(batch.messages,encode(positions),bool(self.backlog_rooms))

    def health_snapshot(self):return self.health


def create_group_source(config):return NativeGroupSource(config)
