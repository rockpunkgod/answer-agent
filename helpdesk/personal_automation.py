"""Fresh authorized personal-WeChat records -> existing WeCom ACK Outbox."""
from dataclasses import fields
from datetime import datetime,timezone,timedelta
import json
from pathlib import Path
from .collector_dispatch import CollectorDispatcher
from .collector_storage import CollectorStore
from .message_sources import NormalizedMessage
from .performance_rules import timestamp
from .storage import encode,now

HELD='PERSONAL_AUTOMATION_INPUT_HELD'
IGNORED='PERSONAL_AUTOMATION_INPUT_IGNORED'


def validate_scope(scope):
    if (not isinstance(scope,dict) or set(scope)!={'account_id','rooms','activated_at','reviewer','evidence'}
            or not all(isinstance(scope[k],str) and scope[k].strip() for k in ('account_id','reviewer','evidence'))
            or not isinstance(scope['rooms'],dict) or not scope['rooms']
            or any(not isinstance(k,str) or not k.endswith('@chatroom') or not isinstance(v,str) or not v.strip()
                   for k,v in scope['rooms'].items()) or len(set(scope['rooms'].values()))!=len(scope['rooms'])):
        raise ValueError('EXPLICIT_PERSONAL_AUTOMATION_SCOPE_REQUIRED')
    timestamp(scope['activated_at'])
    return scope


def admit_pending(store,collector_path,scope,*,self_sender_ids=(),teacher_sender_ids=(),replica_config=None):
    validate_scope(scope)
    collector=CollectorStore.__new__(CollectorStore);collector.path=str(Path(collector_path).resolve(strict=True))
    dispatcher=CollectorDispatcher(collector,store,self_sender_ids=self_sender_ids,teacher_sender_ids=teacher_sender_ids,
                                   ack_room_names=tuple(scope['rooms'].values()))
    # Paused LIVE arrivals remain work after resume; the original SLA records
    # lateness. Only the explicit activation boundary excludes old imports.
    minimum=timestamp(scope['activated_at']).isoformat()
    with collector.connect() as source:
        source.execute('ATTACH DATABASE ? AS business',(str(Path(store.path).resolve(strict=True)),))
        rows=source.execute('''SELECT m.* FROM messages m JOIN events e ON e.message_id=m.message_id
            WHERE e.mode='LIVE' AND m.source_type='personal_wechat_local'
            AND julianday(m.sent_at_utc)>=julianday(?) AND NOT EXISTS (
                SELECT 1 FROM business.audit a WHERE a.event IN (?,?,?)
                AND json_extract(a.details,'$.message_id')=m.message_id)
            ORDER BY julianday(m.sent_at_utc),m.rowid LIMIT 100''',
            (minimum,dispatcher.PERSONAL_AUTO_ADMISSION,HELD,IGNORED)).fetchall()
    result={'queued':0,'held':0,'ignored':0}
    for row in rows:
        mid=row['message_id']
        if store.one('''SELECT 1 FROM audit WHERE event IN (?,?,?) AND json_extract(details,'$.message_id')=?''',
                     (dispatcher.PERSONAL_AUTO_ADMISSION,HELD,IGNORED,mid)):
            continue
        values=dict(row)
        for key in ('raw_payload','sent_at_raw'):values[key]=json.loads(values[key])
        message=NormalizedMessage(**{f.name:values[f.name] for f in fields(NormalizedMessage)})
        raw=message.raw_payload
        if (raw.get('account_id')!=scope['account_id'] or raw.get('room_username') not in scope['rooms']
                or not dispatcher._question_request(message)
                or not dispatcher._eligible_personal_student(message,scope['account_id'])):
            with store.transaction():
                store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                    (IGNORED,encode({'message_id':mid,'reason':'OUTSIDE_AUTHORIZED_STUDENT_QUESTION_SCOPE'}),now()))
            result['ignored']+=1
            continue
        try:
            # ACK admission never waits for image reading, a browser or a model.
            # The answer worker enriches verified media after the actual ACK.
            dispatcher.bind_same_name_wecom(mid,target_group_name=scope['rooms'][raw['room_username']],
                reviewer=scope['reviewer'],evidence=scope['evidence'])
            dispatcher.admit_personal_automatic(mid,scope=scope,reviewer=scope['reviewer'],evidence=scope['evidence'])
            result['queued']+=1
            # Send this ACK before fetching another potentially slow image.
            break
        except ValueError as error:
            code=str(error)
            # Only our invariant codes are persisted, never external exception strings.
            if not code.isascii() or not code.replace('_','').isalnum() or len(code)>100:code='SOURCE_REVIEW_REQUIRED'
            with store.transaction():
                store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                              (HELD,encode({'message_id':mid,'reason':code}),now()))
            result['held']+=1
    return result
