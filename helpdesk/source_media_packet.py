"""Nearby real image messages for one DeepSeek source review, not a new queue.

Time proximity only selects candidates. DeepSeek must explicitly confirm one
material and all encoding candidates before another source is context-bound.
Original messages, attachments, clocks and successful ACKs are never rewritten.
"""
from hashlib import sha256
import json
from pathlib import Path

from .collector_dispatch import CollectorDispatcher
from .collector_storage import CollectorStore
from .personal_wechat_replica import media_source_digest
from .storage import encode, now

BOUND = 'SOURCE_MEDIA_PACKET_BOUND'
SHARED = 'SOURCE_MEDIA_PACKET_ACK_SHARED'


def _reader(collector, store, filters):
    reader=CollectorDispatcher.__new__(CollectorDispatcher)
    reader.collector,reader.business=collector,store
    reader.self_sender_ids=frozenset(filters.get('self_sender_ids',()))
    reader.teacher_sender_ids=frozenset(filters.get('teacher_sender_ids',()))
    return reader


def propose(store,collector,task,source,filters,*,workspace=None,require_running=lambda:None):
    if source['source_type']!='windows_gui' or source['message_type']!='image':return None
    raw=json.loads(source['raw_payload'])
    if (raw.get('observation') or {}).get('backend')!='WIN32_PRINTWINDOW_NATIVE_HISTORY':return None
    rows=store.all('''SELECT t.*,m.source_sent_at FROM collector_answer_tasks t JOIN messages m
        ON m.id=t.business_message_id WHERE m.binding_id=(SELECT binding_id FROM messages WHERE id=?)
        AND t.mode='LIVE' AND t.state IN ('ACK_QUEUED','WAITING_MEDIA')
        AND julianday(m.source_sent_at) BETWEEN julianday(?) AND julianday(?)+120.0/86400
        ORDER BY julianday(m.source_sent_at),m.rowid LIMIT 7''',
        (task['business_message_id'],source['sent_at_local'],source['sent_at_local']))
    reader=_reader(collector,store,filters);entries=[]
    with collector.connect() as db:
        for candidate in rows:
            row=db.execute('SELECT * FROM messages WHERE message_id=?',(candidate['collector_message_id'],)).fetchone()
            if not row or row['message_type'] not in ('image','text'):continue
            other=json.loads(row['raw_payload'])
            if (other.get('observation') or {}).get('backend')!='WIN32_PRINTWINDOW_NATIVE_HISTORY':continue
            if (candidate['id']!=task['id'] and store.one("SELECT 1 FROM audit WHERE event='PERSONAL_SOURCE_UNDERSTANDING_STARTED' AND json_extract(details,'$.collector_task_id')=?",(candidate['id'],))
                    and not store.one("SELECT 1 FROM audit WHERE event='PERSONAL_SOURCE_PREPARATION_SUPERSEDED_UNSUBMITTED' AND json_extract(details,'$.collector_task_id')=?",(candidate['id'],))):
                raise ValueError('NEARBY_IMAGE_ALREADY_HAS_ITS_OWN_MODEL_REQUEST')
            message=store.one('SELECT * FROM messages WHERE id=?',(candidate['business_message_id'],))
            if row['message_type']=='image' and not all(a.get('sha256') and a.get('path') for a in json.loads(message['attachments'])):
                from .native_media import acquire
                from .runtime_paths import workspace_root
                acquire(workspace or workspace_root(),dict(collector=dict(database=str(collector.path))),row['message_id'],require_running)
                reader.refresh_received_media(candidate['id'])
                message=store.one('SELECT * FROM messages WHERE id=?',(candidate['business_message_id'],))
            reader._checked_source(db,candidate,reader._receipt_transport(message),promotion=True)
            entries.append(dict(collector_task_id=candidate['id'],collector_message_id=row['message_id'],
                business_message_id=message['id'],source_sha256=media_source_digest(row),
                source_sent_at=message['source_sent_at'],message_type=row['message_type'],
                text=row['normalized_text'] or row['raw_content'],attachments=json.loads(message['attachments'])))
    if len(entries)<2:return None
    if len(entries)>6 or entries[0]['collector_task_id']!=task['id']:
        raise ValueError('BOUNDED_EARLIEST_SOURCE_MEDIA_PACKET_REQUIRED')
    packet=dict(format_version=1,root_task_id=task['id'],captured_at=now(),sources=entries,filters=filters)
    verify(store,collector,source,packet)
    return packet


def verify(store,collector,source,packet):
    if not isinstance(packet,dict):raise ValueError('SOURCE_MEDIA_PACKET_CHANGED')
    entries=packet.get('sources') if isinstance(packet,dict) else None
    if (packet.get('format_version')!=1 or not isinstance(entries,list) or not 2<=len(entries)<=6
            or packet.get('root_task_id')!=entries[0].get('collector_task_id')
            or entries[0].get('collector_message_id')!=source['message_id']
            or len({entry['collector_message_id'] for entry in entries})!=len(entries)):
        raise ValueError('SOURCE_MEDIA_PACKET_CHANGED')
    reader=_reader(collector,store,packet['filters']);root_message=None;account=None
    with collector.connect() as db:
        for index,entry in enumerate(entries):
            task=store.one('SELECT * FROM collector_answer_tasks WHERE id=?',(entry['collector_task_id'],))
            row=db.execute('SELECT * FROM messages WHERE message_id=?',(entry['collector_message_id'],)).fetchone()
            message=store.one('SELECT * FROM messages WHERE id=?',(entry['business_message_id'],))
            if (not task or not row or not message or task['business_message_id']!=message['id']
                    or task['collector_message_id']!=row['message_id'] or task['mode']!='LIVE'
                    or row['room_id']!=source['room_id'] or row['sender_id']!=source['sender_id']
                    or row['message_type']!=entry.get('message_type','image') or row['message_type'] not in ('image','text')
                    or ('text' in entry and entry['text']!=(row['normalized_text'] or row['raw_content']))
                    or media_source_digest(row)!=entry['source_sha256']
                    or message['source_sent_at']!=entry['source_sent_at']
                    or json.loads(message['attachments'])!=entry['attachments']):
                raise ValueError('SOURCE_MEDIA_PACKET_SOURCE_CHANGED')
            raw=json.loads(row['raw_payload']);recipe=(raw.get('observation') or {}).get('recipe') or {}
            if not index:
                root_message=message;account=recipe.get('account_hash')
            if (not account or recipe.get('account_hash')!=account or message['binding_id']!=root_message['binding_id']):
                raise ValueError('SOURCE_MEDIA_PACKET_ACCOUNT_OR_STUDENT_CHANGED')
            if index:
                if task['state']=='MEDIA_BOUND' and json.loads(task['decision_json']).get('media_root_task_id')!=packet['root_task_id']:
                    raise ValueError('SOURCE_MEDIA_ALREADY_BOUND_ELSEWHERE')
            # The root's aggregate is checked here, so only that recursive
            # aggregate call is skipped. All original source guards still run.
            reader._checked_source(db,task,reader._receipt_transport(message),promotion=True,validate_media=False)
            expected=reader._source_attachments(row,promotion=True)
            if expected!=entry['attachments']:raise ValueError('SOURCE_MEDIA_PACKET_ATTACHMENT_CHANGED')
            for item in entry['attachments']:
                path=Path(item['path']).resolve(strict=True)
                if not path.is_file() or sha256(path.read_bytes()).hexdigest()!=item['sha256']:
                    raise ValueError('SOURCE_MEDIA_PACKET_IMAGE_CHANGED')
    root=store.one('SELECT * FROM collector_answer_tasks WHERE id=?',(packet['root_task_id'],))
    saved=json.loads(root['decision_json'])
    if saved.get('source_media_packet'):
        proof=saved.get('source_media_binding_proof') or {}
        rows=store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.root_task_id')=?",(BOUND,packet['root_task_id']))
        if (saved['source_media_packet']!=packet or proof.get('packet_sha256')!=sha256(encode(packet).encode()).hexdigest()
                or len(rows)!=1 or json.loads(rows[0][0])!=proof):
            raise ValueError('SOURCE_MEDIA_BOUND_AUDIT_CHANGED')
        _capture_decision(packet,proof['capture_proof'],proof['model_binding'])
    return packet


def attachments(packet):
    result=[];seen=set()
    for entry in packet['sources']:
        for item in entry['attachments']:
            if item['sha256'] not in seen:
                result.append(item);seen.add(item['sha256'])
    if not 1<=len(result)<=8:raise ValueError('BOUNDED_SOURCE_MEDIA_FILES_REQUIRED')
    return result


def model_evidence(packet):
    return [dict(source_message_id=entry['collector_message_id'],
        message_type=entry.get('message_type','image'),student_words=entry.get('text','') if entry.get('message_type')=='text' else '',
        files=[dict(filename=Path(item['path']).name,sha256=item['sha256'],
            encoding_candidate_pool=len(entry['attachments'])>1,
            original_archive_verified=item.get('original_archive_verified') is True)
            for item in entry['attachments']]) for entry in packet['sources']]


def validate_decision(packet,value,*,allow_unbound_request=False):
    binding=value.get('source_media_binding') or {}
    expected=[entry['collector_message_id'] for entry in packet['sources']]
    images=[entry['collector_message_id'] for entry in packet['sources'] if entry.get('message_type','image')=='image']
    requests=[entry['collector_message_id'] for entry in packet['sources'] if entry.get('message_type')=='text']
    if (value.get('state')!='CLEAR'
            or binding.get('state')!='SAME_MATERIAL' or binding.get('source_message_ids') not in (expected,images)
            or binding.get('encoding_candidates_agree') is not True):
        raise ValueError('DEEPSEEK_SOURCE_MEDIA_RELATION_REQUIRES_REVIEW')
    request_binding=value.get('source_request_binding') or {}
    if (requests and binding.get('source_message_ids')!=expected and not allow_unbound_request
            and (request_binding.get('state')!='SAME_REQUEST' or request_binding.get('source_message_ids')!=requests)):
        raise ValueError('SOURCE_REQUEST_BINDING_REQUIRED')
    return binding


def _capture_decision(packet,proof,expected):
    path=Path(proof['path']).resolve(strict=True)
    if (path.parent.name!=packet['root_task_id'] or path.name not in
            (packet['root_task_id']+'-intake.answer.json',packet['root_task_id']+'-intake-order.answer.json',packet['root_task_id']+'-intake-format.answer.json')
            or sha256(path.read_bytes()).hexdigest()!=proof['sha256']):
        raise ValueError('SOURCE_MEDIA_MODEL_CAPTURE_CHANGED')
    from .question_matching import decode_matching_text
    from .ego_capture_text import read_proof
    value=decode_matching_text(read_proof(proof))
    if validate_decision(packet,value)!=expected:raise ValueError('SOURCE_MEDIA_MODEL_BINDING_CHANGED')


def bind(store,collector,source,packet,value,capture_proof):
    decision=validate_decision(packet,value);verify(store,collector,source,packet)
    _capture_decision(packet,capture_proof,decision)
    digest=sha256(encode(packet).encode()).hexdigest();root=packet['sources'][0]
    with store.transaction():
        task=store.one('SELECT * FROM collector_answer_tasks WHERE id=?',(packet['root_task_id'],))
        saved=json.loads(task['decision_json'])
        if task['state']!='RESOLVED':raise ValueError('ROOT_SOURCE_MUST_RESOLVE_BEFORE_MEDIA_BINDING')
        if saved.get('source_media_packet') not in (None,packet):raise ValueError('SOURCE_MEDIA_PACKET_CHANGED')
        proof=dict(packet_sha256=digest,collector_path=str(Path(collector.path).resolve()),
            root_task_id=task['id'],model_binding=decision,capture_proof=capture_proof)
        if saved.get('source_media_packet'):
            if saved.get('source_media_binding_proof')!=proof:raise ValueError('SOURCE_MEDIA_BINDING_PROOF_CHANGED')
            return
        for entry in packet['sources'][1:]:
            child=store.one('SELECT * FROM collector_answer_tasks WHERE id=?',(entry['collector_task_id'],))
            ack=store.one("SELECT * FROM outbox WHERE message_id=? AND purpose='ACK'",(entry['business_message_id'],))
            delivered=bool(ack and ack['state']=='SENT_UI_CONFIRMED' and ack['simulated']==0
                and store.one("""SELECT 1 FROM delivery_checks WHERE outbox_id=? AND status='SENT_UI_CONFIRMED'
                    AND json_extract(evidence,'$.confirmed')=1 AND json_extract(evidence,'$.simulated')=0""",(ack['id'],)))
            unattempted=bool(ack and ack['state']=='PENDING'
                and not store.one('SELECT 1 FROM delivery_checks WHERE outbox_id=?',(ack['id'],))
                and not store.one("SELECT 1 FROM audit WHERE outbox_id=? AND event='TASK_SEND_STARTED'",(ack['id'],)))
            if child['state'] not in ('ACK_QUEUED','WAITING_MEDIA') or not (delivered or unattempted):
                raise ValueError('SOURCE_MEDIA_CHILD_ACK_MUST_BE_UNATTEMPTED')
            primary=store.one("SELECT * FROM outbox WHERE message_id=? AND purpose='ACK'",(root['business_message_id'],))
            if not primary or primary['state']!='SENT_UI_CONFIRMED' or primary['simulated']!=0:
                raise ValueError('SOURCE_MEDIA_ROOT_REAL_ACK_REQUIRED')
            store.execute("UPDATE collector_answer_tasks SET state='MEDIA_BOUND',reason=NULL,decision_json=?,resolved_at=? WHERE id=?",
                (encode({**json.loads(child['decision_json']), 'media_root_task_id':task['id'],
                    'source_media_packet_sha256':digest}),now(),child['id']))
            if unattempted:
                store.execute("UPDATE outbox SET state='CANCELLED',last_error='SHARED_SOURCE_MEDIA_ACK' WHERE id=?",(ack['id'],))
            store.execute('INSERT INTO audit(event,outbox_id,details,created_at) VALUES(?,?,?,?)',
                (SHARED if unattempted else 'SOURCE_MEDIA_CHILD_ACK_ALREADY_CONFIRMED',ack['id'],encode(dict(message_id=entry['business_message_id'],child_task_id=child['id'],
                    primary_outbox_id=primary['id'],**proof)),now()))
        store.execute('UPDATE collector_answer_tasks SET decision_json=? WHERE id=?',
            (encode({**saved,'source_media_packet':packet,'source_media_binding_proof':proof}),task['id']))
        store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',(BOUND,encode(proof),now()))


def shared_ack(store,message_id):
    rows=store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.message_id')=?",(SHARED,message_id))
    if not rows:return None
    if len(rows)!=1:raise ValueError('SOURCE_MEDIA_SHARED_ACK_AMBIGUOUS')
    proof=json.loads(rows[0][0]);collector=CollectorStore.__new__(CollectorStore);collector.path=proof['collector_path']
    root=store.one('SELECT * FROM collector_answer_tasks WHERE id=?',(proof['root_task_id'],))
    saved=json.loads(root['decision_json']);packet=saved['source_media_packet']
    source=collector.get_message(packet['sources'][0]['collector_message_id'])
    verify(store,collector,source,packet)
    if saved['source_media_binding_proof']!= {k:v for k,v in proof.items() if k not in ('message_id','child_task_id','primary_outbox_id')}:
        raise ValueError('SOURCE_MEDIA_SHARED_ACK_CHANGED')
    ack=store.one('SELECT * FROM outbox WHERE id=?',(proof['primary_outbox_id'],))
    if not ack or ack['message_id']!=root['business_message_id'] or ack['purpose']!='ACK' or ack['body']!='收到':
        raise ValueError('SOURCE_MEDIA_ROOT_ACK_CHANGED')
    return ack


def effective_attachments(store,message):
    original=json.loads(message['attachments'])
    if not store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='collector_answer_tasks'"):return original
    task=store.one('SELECT * FROM collector_answer_tasks WHERE business_message_id=?',(message['id'],))
    saved=json.loads(task['decision_json']) if task else {}
    packet=saved.get('source_media_packet')
    if not packet:return original
    proof=saved['source_media_binding_proof'];collector=CollectorStore.__new__(CollectorStore)
    collector.path=proof['collector_path'];source=collector.get_message(task['collector_message_id'])
    verify(store,collector,source,packet)
    return attachments(packet)
