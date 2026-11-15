"""Read-only live view of original workers, dispatcher calls and durable facts."""
from contextlib import closing
from datetime import datetime,timezone
import json
from pathlib import Path
import sqlite3

from . import model_activity
from .error_catalog import describe


def snapshot(server):
    root=Path(server.db_path).resolve().parent.parent
    answer=server.automatic_answer;delivery=server.automatic_delivery
    config=answer.config or {};groups=(delivery.desktop_config or {}).get('groups',[])
    keys=config.get('source_group_keys') or [g['group_key'] for g in groups]
    names={g['group_key']:g['header_name'] for g in groups}
    collector=server.collector_supervisor.snapshot() if server.collector_supervisor else {}
    health=((collector or {}).get('last_result') or {}).get('source_health',{}).get('groups',{})
    runtime=dict(answer_busy=answer.lock.locked(),answer_paused=answer.pause_requested.is_set(),
        delivery_busy=delivery.lock.locked(),delivery_paused=delivery.pause_requested.is_set(),
        answer_result=answer.last_result,delivery_result=delivery.last_result,
        answer_error=answer.error_type,delivery_error=delivery.error_type,
        collector_running=bool((collector or {}).get('worker_alive')),
        collector_state=(collector or {}).get('state'),collector_health=(collector or {}).get('health'))
    result=dict(application='answer-agent-monitor',observed_at=datetime.now(timezone.utc).isoformat(),
        timezone='Asia/Tokyo',runtime=runtime,model=model_activity.snapshot(root),groups=[],tasks=[],events=[],
        counts=dict(sources=0,manual_holds=0,answer_pending=0,answer_confirmed=0,unknown=0),performance={})
    result['diagnostics']=[]
    call=result['model'].get('active') or result['model'].get('latest') or {}
    if call.get('state') in ('FAILED','INTERRUPTED'):
        result['diagnostics'].append(call.get('diagnostic') or describe(call.get('reason') or 'LOCAL_DISPATCH_RESULT_UNRECORDED','runtime'))
    model_config=root/'data/private/production/dispatcher.local.json'
    if model_config.is_file():result['model']['configured_model']=json.loads(model_config.read_text(encoding='utf-8-sig')).get('model')
    holds=root/'data/private/production/manual-reply-holds.json'
    claims=json.loads(holds.read_text(encoding='utf8')).get('claims',[]) if holds.is_file() else []
    result['groups']=[dict(name=names.get(key,key),group_key=key,
        **health.get(names.get(key),dict(state='WAITING'))) for key in keys]
    for group in result['groups']:
        if group.get('error_code'):
            item=dict(describe(group['error_code'],'receive'),group=group['name'],at=group.get('last_attempt_at'))
            result['diagnostics'].append(item);group['diagnostic']=item
    for stage,reason in (('teach',answer.error_type),('delivery',delivery.error_type)):
        if reason:result['diagnostics'].append(describe(reason,stage))
    if not keys:return result
    marks=','.join('?' for _ in keys)
    with closing(sqlite3.connect(Path(server.db_path).resolve().as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'collector_answer_tasks' in tables:
            rows=db.execute('''SELECT t.id,t.state,t.reason,t.business_message_id,m.source_sent_at,m.raw_text,
                b.group_key,b.display_name FROM collector_answer_tasks t JOIN messages m ON m.id=t.business_message_id
                JOIN bindings b ON b.id=m.binding_id WHERE b.group_key IN ('''+marks+''')
                AND m.source='collector:windows_gui' ORDER BY t.rowid DESC LIMIT 20''',keys).fetchall()
            for row in rows:
                item={k:row[k] for k in ('id','state','reason','business_message_id','source_sent_at','group_key')}
                item.update(student=row['display_name'],group_name=names.get(row['group_key']),summary='题图' if row['raw_text']=='[图片]' else row['raw_text'][:90])
                claim=next((c for c in claims if c['group_key']==row['group_key'] and c['student_name']==row['display_name']
                    and row['source_sent_at'] and datetime.fromisoformat(c['hold_from'])<=datetime.fromisoformat(row['source_sent_at'])<datetime.fromisoformat(c['hold_until'])),None)
                if claim:
                    item.update(manual_hold=True,state='MANUAL_REPLY_REQUIRES_READBACK')
                    issue=dict(describe(item['state'],'recovery'),task_id=item['id'],group=item['group_name'],student=item['student'])
                    result['diagnostics'].append(issue);item['diagnostic']=issue
                result['tasks'].append(item)
            result['counts']['sources']=db.execute('''SELECT count(*) FROM collector_answer_tasks t JOIN messages m ON m.id=t.business_message_id
                JOIN bindings b ON b.id=m.binding_id WHERE b.group_key IN ('''+marks+") AND m.source='collector:windows_gui'",keys).fetchone()[0]
            result['counts']['manual_holds']=sum(bool(t.get('manual_hold')) for t in result['tasks'])
        outbox=db.execute('''SELECT o.id,o.purpose,o.state,o.last_error,o.sent_at,o.run_id,b.group_key,b.display_name,m.source AS source_kind
            FROM outbox o JOIN bindings b ON b.id=o.binding_id JOIN messages m ON m.id=o.message_id WHERE b.group_key IN ('''+marks+''')
            AND o.simulated=0 ORDER BY o.rowid DESC LIMIT 60''',keys).fetchall()
        result['outbox']=[dict(r,group_name=names.get(r['group_key'])) for r in outbox]
        for item in result['outbox']:
            if item['state']=='SEND_UNKNOWN' or item['state'] in ('FAILED','STALE') and item['source_kind']=='collector:windows_gui':
                reason=item['last_error'] or item['state']
                if item['state']=='SEND_UNKNOWN':
                    from .receipt_diagnostics import saved_reason
                    saved=db.execute('SELECT evidence FROM delivery_checks WHERE outbox_id=? ORDER BY rowid DESC LIMIT 1',(item['id'],)).fetchone()
                    reason=saved_reason(json.loads(saved[0])) if saved else 'READBACK_EVIDENCE_INCOMPLETE'
                issue=dict(describe(reason,'delivery'),task_id=item['id'],group=item['group_name'],original_error=item['last_error'])
                result['diagnostics'].append(issue);item['diagnostic']=issue
        totals=db.execute('''SELECT o.purpose,o.state,count(*) AS n FROM outbox o JOIN bindings b ON b.id=o.binding_id
            WHERE b.group_key IN ('''+marks+') AND o.simulated=0 GROUP BY o.purpose,o.state',keys).fetchall()
        result['counts'].update(answer_pending=sum(r['n'] for r in totals if r['purpose'] in ('ANSWER','CORRECTION') and r['state'] in ('PENDING','SENDING','FAILED')),
            answer_confirmed=sum(r['n'] for r in totals if r['purpose'] in ('ANSWER','CORRECTION') and r['state']=='SENT_UI_CONFIRMED'),
            unknown=sum(r['n'] for r in totals if r['state']=='SEND_UNKNOWN'))
        if 'reviewed_question_queue' in tables:
            result['queue']=[dict(r,group_name=names.get(r['group_key'])) for r in db.execute('''SELECT q.task_id,q.run_id,q.phase,q.last_error,b.group_key,
                b.display_name AS student,json_extract(r.input_json,'$.student_question.number') AS question_number
                FROM reviewed_question_queue q JOIN operator_tasks t ON t.id=q.task_id JOIN runs r ON r.id=q.run_id
                JOIN bindings b ON b.id=t.binding_id WHERE b.group_key IN ('''+marks+') ORDER BY q.rowid DESC LIMIT 20',keys)]
        if 'performance_units' in tables:
            result['performance']=dict(db.execute('SELECT status,count(*) FROM performance_units GROUP BY status'))
        rows=db.execute('''SELECT a.event,a.created_at,a.run_id,a.outbox_id FROM audit a
            LEFT JOIN outbox o ON o.id=a.outbox_id LEFT JOIN runs r ON r.id=a.run_id
            LEFT JOIN questions q ON q.id=r.question_id
            LEFT JOIN cases c ON c.id=COALESCE(a.case_id,o.case_id,q.case_id)
            LEFT JOIN bindings b ON b.id=COALESCE(o.binding_id,c.binding_id)
            WHERE b.group_key IN ('''+marks+''') AND a.event IN
            ('GENERATION_STARTED','GENERATION_FINISHED','TEACHING_QUALITY_REVIEW_CAPTURED','TASK_SEND_STARTED',
             'TASK_SEND_CONFIRMED','TASK_SEND_PART_CONFIRMED','TASK_SEND_NEEDS_ATTENTION','SENT_UI_CONFIRMED',
             'SEND_UNKNOWN','NATIVE_PREPARATION_ONLY_CONFIRMED') ORDER BY a.id DESC LIMIT 15''',keys)
        result['events']=[dict(row) for row in rows]
    return result
