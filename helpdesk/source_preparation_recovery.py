"""Recover a native batch only when its failed preparations never reached a page."""
from hashlib import sha256
import json
from pathlib import Path
import re

from .storage import encode,now


def unsubmitted_failure(directory,absent_spaces,started,reason):
    states=list(directory.glob('*.state.json'));scripts=list(directory.glob('round-*.mjs'))
    if not states:
        if scripts or (started and reason!='EGO_PAGE_HAS_UNRESOLVED_REQUEST'):
            raise ValueError('SOURCE_RECOVERY_NOT_PROVEN_UNSUBMITTED')
        return []
    if len(states)!=1 or len(scripts)!=1:raise ValueError('SOURCE_RECOVERY_TERMINAL_FAILURE_REQUIRED')
    state=json.loads(states[0].read_text(encoding='utf8'))
    match=re.search(r'await run\((\{.*\})\);\s*$',scripts[0].read_text(encoding='utf8'),re.S)
    request=json.loads(match[1]) if match else {}
    error=scripts[0].with_suffix('.stderr');failure=error.read_text(encoding='utf8')
    if (state.get('phase')!='PREPARING' or set(state)-{'phase','fingerprint'}
            or request.get('fingerprint')!=state['fingerprint'] or request.get('capture_only') is not False
            or request.get('space_id') not in absent_spaces
            or failure.splitlines()[0]!=f"Error: task space not found: {request['space_id']}"
            or 'nodejs process exited with code 1' not in failure):
        raise ValueError('SOURCE_RECOVERY_NOT_PROVEN_UNSUBMITTED')
    return [dict(path=str(p),sha256=sha256(p.read_bytes()).hexdigest()) for p in [states[0],scripts[0],error]]


def authorize(root,store,collector_config,task_id,client,*,check_only=False):
    from .collector_dispatch import CollectorDispatcher
    from .collector_storage import CollectorStore
    from .ego_browser import page_control_directory
    from .personal_answer_intake import STARTED,HELD,RECOVERY
    root=Path(root).resolve()
    current=client.state()
    if (current['desktop_controls']['answer']['enabled'] is not False
            or current['automatic_answer']['busy'] or current['automatic_answer'].get('native_call_pending')):
        raise ValueError('SOURCE_RECOVERY_REQUIRES_IDLE_ANSWER_WORKER')
    from .wecom_native_history import checked_file
    pointer=json.loads((root/'data/private/source-preparation-recovery/browser-proof.latest.json').read_text(encoding='utf8'))
    proof_path=checked_file(pointer['path'],pointer['sha256'],root)
    proof=json.loads(proof_path.read_text(encoding='utf8'))
    settings=json.loads((root/'data/private/production/answer.local.json').read_text(encoding='utf-8-sig'))
    if (settings['space_id']!=proof['space_id'] or proof.get('input_performed') is not False
            or proof.get('logged_in') is not True or proof.get('editor_empty') is not True or proof.get('answer_count')!=0):
        raise ValueError('SOURCE_RECOVERY_EMPTY_LOGGED_IN_PAGE_REQUIRED')
    control=page_control_directory()/f"space-{proof['space_id']}-{proof['page']}"
    for owner in control.parent.glob(control.name+'*.owner'):
        state=json.loads(Path(owner.read_text(encoding='utf8')).read_text(encoding='utf8'))
        if state.get('phase')!='CAPTURED':raise ValueError('SOURCE_RECOVERY_PAGE_HAS_UNRESOLVED_REQUEST')
    origin=store.one('''SELECT t.*,m.binding_id,m.source_sent_at FROM collector_answer_tasks t
        JOIN messages m ON m.id=t.business_message_id WHERE t.id=?''',(task_id,))
    if not origin or store.one("SELECT 1 FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=?",(STARTED,task_id)):
        raise ValueError('SOURCE_RECOVERY_ROOT_MUST_BE_UNSUBMITTED')
    prior=store.one("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=? ORDER BY id DESC LIMIT 1",(HELD,task_id))
    if not prior or json.loads(prior[0]).get('error_type')!='KeyError':
        raise ValueError('SOURCE_RECOVERY_ORIGINAL_NATIVE_PREPARATION_FAILURE_REQUIRED')
    candidates=store.all('''SELECT t.* FROM collector_answer_tasks t JOIN messages m ON m.id=t.business_message_id
        WHERE m.binding_id=? AND t.mode='LIVE' AND t.state IN ('ACK_QUEUED','WAITING_MEDIA')
        AND julianday(m.source_sent_at) BETWEEN julianday(?) AND julianday(?)+120.0/86400
        ORDER BY julianday(m.source_sent_at),m.rowid LIMIT 7''',
        (origin['binding_id'],origin['source_sent_at'],origin['source_sent_at']))
    if not 2<=len(candidates)<=6 or candidates[0]['id']!=task_id:
        raise ValueError('BOUNDED_EARLIEST_SOURCE_MEDIA_PACKET_REQUIRED')
    collector=CollectorStore.__new__(CollectorStore);collector.path=str(Path(collector_config['collector']['database']).resolve(strict=True))
    dispatcher=CollectorDispatcher(collector,store,processing_mode='CASE_RESOLUTION')
    failures=[]
    for task in candidates:
        message=store.one('SELECT * FROM messages WHERE id=?',(task['business_message_id'],))
        with collector.connect() as db:
            dispatcher._checked_source(db,task,dispatcher._receipt_transport(message),promotion=True)
        source=collector.get_message(task['collector_message_id'])
        if source['source_type']!='windows_gui':raise ValueError('ORIGINAL_NATIVE_IMAGE_RECEIPT_REQUIRED')
        directory=root/'data/private/source-understanding'/task['id']
        started=store.one("SELECT 1 FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=?",(STARTED,task['id']))
        held=store.one("SELECT id,details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=? ORDER BY id DESC LIMIT 1",(HELD,task['id']))
        if not held:raise ValueError('SOURCE_RECOVERY_TERMINAL_FAILURE_REQUIRED')
        reason=json.loads(held['details']).get('reason')
        files=unsubmitted_failure(directory,proof['original_spaces_absent'],bool(started),reason)
        failures.append(dict(collector_task_id=task['id'],held_event_id=held['id'],files=files,
            no_request_started=not bool(started),submission_performed=False))
    if check_only:return dict(state='SOURCE_PREPARATION_RECOVERY_CHECKED',failures=failures)
    with store.transaction():
        for item in failures[1:]:
            store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
                ('PERSONAL_SOURCE_PREPARATION_SUPERSEDED_UNSUBMITTED',encode(dict(item,root_task_id=task_id)),now()))
        store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',
            (RECOVERY,encode(dict(collector_task_id=task_id,failures=failures,
                browser_proof=dict(path=str(proof_path),sha256=sha256(proof_path.read_bytes()).hexdigest()),
                original_records_preserved=True,external_action_performed=False)),now()))
    return dict(state='NATIVE_SOURCE_PREPARATIONS_RECOVERED',collector_task_id=task_id,
        original_records_preserved=True,external_action_performed=False)


def recover_ready_media(root,store,collector_config,task_id,client):
    """Advance an actually completed media stage, preserving every web result."""
    from .collector_storage import CollectorStore
    from .collector_dispatch import CollectorDispatcher
    from .personal_answer_intake import RECOVERY,HELD
    current=client.state()
    if current['automatic_answer']['busy'] or current['desktop_controls']['answer']['enabled'] is not False:
        raise ValueError('SOURCE_RECOVERY_REQUIRES_IDLE_ANSWER_WORKER')
    task=store.one('SELECT * FROM collector_answer_tasks WHERE id=?',(task_id,))
    message=store.one('SELECT * FROM messages WHERE id=?',(task['business_message_id'],)) if task else None
    advanced=bool(task and task['state']=='ACK_QUEUED' and store.one("SELECT 1 FROM audit WHERE event='PERSONAL_SOURCE_MEDIA_READY' AND json_extract(details,'$.collector_task_id')=?",(task_id,)))
    if (not task or not (advanced or task['state']=='WAITING_MEDIA' and task['reason']=='NATIVE_CACHE_NOT_READY')
            or not message or message['status']!='ACK_ONLY' or message['question_id']):
        raise ValueError('SOURCE_RECOVERY_COMPLETED_MEDIA_REQUIRED')
    directory=Path(root)/'data/private/source-understanding'/task_id
    captures=[]
    for state_path in directory.glob('*.state.json'):
        state=json.loads(state_path.read_text(encoding='utf8'));capture=state_path.with_name(state_path.name.replace('.state.json','.answer.json'))
        if state.get('phase')!='CAPTURED' or sha256(capture.read_bytes()).hexdigest()!=state.get('output_sha256'):
            raise ValueError('ORIGINAL_CAPTURE_NOT_COMPLETE_OR_CHANGED')
        captures.append(dict(path=str(capture),sha256=state['output_sha256']))
    if not captures:raise ValueError('ORIGINAL_CAPTURE_NOT_COMPLETE_OR_CHANGED')
    collector=CollectorStore.__new__(CollectorStore);collector.path=str(Path(collector_config['collector']['database']).resolve(strict=True))
    dispatcher=CollectorDispatcher(collector,store,processing_mode='CASE_RESOLUTION')
    dispatcher.refresh_received_media(task_id)
    with store.transaction():
        if store.one('SELECT state FROM collector_answer_tasks WHERE id=?',(task_id,))[0]!='ACK_QUEUED':
            raise ValueError('SOURCE_RECOVERY_COMPLETED_MEDIA_REQUIRED')
        store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',(RECOVERY,encode(dict(
            collector_task_id=task_id,reason='COMPLETED_MEDIA_STAGE_ADVANCED',captures=captures,
            original_ack_unchanged=True,external_action_performed=False)),now()))
    return dict(state='COMPLETED_MEDIA_STAGE_ADVANCED',original_model_results_preserved=True)
