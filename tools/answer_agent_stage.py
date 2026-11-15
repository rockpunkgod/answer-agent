"""Small-model entry over the original workbench and durable records.

This module does not maintain workflow state, select recipients, call a model,
approve answers or send messages. Existing server workers execute the stages.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from hashlib import sha256

from helpdesk.runtime_paths import workspace_root
from helpdesk.workbench_client import WorkbenchClient

ACTIONS=('status','handoff','collect','resume','connect-groups','start-configured','restart-configured','inspect-send','recover-source')

STAGES = {
    'runtime':'answer-agent-operations', 'receive':'answer-agent-receive',
    'ack':'answer-agent-ack', 'media':'answer-agent-media',
    'source-review':'answer-agent-source-review', 'zyb-search':'answer-agent-zyb-search',
    'order-correction':'answer-agent-order-correction', 'question-match':'answer-agent-question-match',
    'teach':'answer-agent-deepseek-web', 'delivery':'answer-agent-delivery',
    'performance':'answer-agent-performance', 'recovery':'answer-agent-recovery',
}
EVENTS = {
    'source-review':('PERSONAL_SOURCE_UNDERSTANDING_STARTED','PERSONAL_SOURCE_UNDERSTANDING_CONFIRMED','PERSONAL_SOURCE_UNDERSTANDING_HELD'),
    'order-correction':('SOURCE_ORDER_CORRECTION_STARTED','SOURCE_ORDER_CORRECTION_CONFIRMED'),
    'question-match':('QUESTION_MATCH_INPUT_FROZEN','QUESTION_MATCH_ATTEMPT_STARTED','QUESTION_MATCH_VERIFIED'),
    'teach':('EGO_TEACH_CAPTURED','EGO_TEACH_CAPTURE_REJECTED','EGO_TEACH_REUSED_FROM_REJECTED',
             'EGO_CAPTURED_DRAFT_REVIEW_PREPARED','TEACHING_QUALITY_REVIEW_STARTED','TEACHING_QUALITY_REVIEW_CAPTURED'),
}


def read_records(database, stage=None, task_id=None):
    """Only saved facts. Opening a status command must not create or migrate a DB."""
    path=Path(database).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        result={'schema_version':db.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0],
                'records_are_delivery_proof':False}
        if stage in (None,'ack','delivery','recovery'):
            purpose="AND purpose='ACK'" if stage=='ack' else ''
            rows=db.execute("SELECT id,purpose,state,sent_at,last_error FROM outbox WHERE 1=1 "+purpose+
                (' AND id=?' if task_id else '')+' ORDER BY rowid DESC LIMIT 20', (task_id,) if task_id else ()).fetchall()
            result['outbox']=[dict(row) for row in rows]
            result['uncertain_send_count']=db.execute("SELECT count(*) FROM outbox WHERE state IN ('SENDING','SEND_UNKNOWN')").fetchone()[0]
        if stage in (None,'receive','media','source-review','order-correction') and 'collector_answer_tasks' in tables:
            rows=db.execute('SELECT id,state,reason,business_message_id FROM collector_answer_tasks'+
                (' WHERE id=?' if task_id else '')+' ORDER BY rowid DESC LIMIT 20',(task_id,) if task_id else ()).fetchall()
            result['source_tasks']=[dict(row) for row in rows]
        if stage in (None,'zyb-search','question-match','teach','recovery'):
            rows=db.execute('SELECT id,state,error FROM runs'+(' WHERE id=?' if task_id else '')+
                ' ORDER BY rowid DESC LIMIT 20',(task_id,) if task_id else ()).fetchall()
            result['runs']=[dict(row) for row in rows]
        if stage=='zyb-search' and task_id:
            run=db.execute('SELECT input_json FROM runs WHERE id=?',(task_id,)).fetchone()
            lookup=json.loads(run[0]).get('question_match_input',{}).get('zyb_image_lookup') if run else None
            result['search_status']=lookup.get('status') if lookup else 'NOT_FROZEN'
            result['image_results']=[{'image_sha256':r.get('image_sha256'),'status':r.get('status'),
                'match_count':r.get('match_count')} for r in (lookup or {}).get('images',[])]
        if stage in EVENTS:
            events=EVENTS[stage];marks=','.join('?' for _ in events)
            rows=db.execute('SELECT event,created_at,run_id,details FROM audit WHERE event IN ('+marks+')'+
                (" AND (run_id=? OR json_extract(details,'$.collector_task_id')=?)" if task_id else '')+
                ' ORDER BY rowid DESC LIMIT 20',(*events,*((task_id,task_id) if task_id else ()))).fetchall()
            result['stage_events']=[dict(event=r['event'],at=r['created_at'],run_id=r['run_id']) for r in rows]
        if stage in (None,'performance') and 'performance_units' in tables:
            result['performance_status_counts']=dict(db.execute('SELECT status,count(*) FROM performance_units GROUP BY status'))
        return result


def snapshot(root, stage=None, task_id=None, *, client=None):
    root=Path(root).resolve(strict=True);client=client or WorkbenchClient()
    private=root/'data/private/production'
    missing=[name for name in ('collector.local.toml','answer.local.json','delivery.local.json') if not (private/name).is_file()]
    result={'contract_version':1,'dispatcher_model':'caller-selected','teaching_backend':'existing_deepseek_web',
            'stage':stage,'skill':STAGES.get(stage,'answer-agent-pipeline'),
            'stage_skills':STAGES,'missing_configuration':missing,'external_action_performed':False}
    try:
        state=client.state()
        result['workbench_available']=True
        result['controls']=state.get('desktop_controls',{})
        result['workers']={section:{k:state.get(section,{}).get(k) for k in ('enabled','paused','busy','error_type','last_result')}
            for section in ('automatic_answer','automatic_delivery')}
        result['workers']['collector']={k:state.get('collector',{}).get('control',{}).get(k)
            for k in ('state','health','worker_alive','error_type','error_code','last_success_at','last_result')}
        result['state']='NEEDS_CONFIGURATION' if missing else 'OBSERVED'
    except (OSError,ValueError):
        result.update(state='WORKBENCH_UNAVAILABLE',workbench_available=False)
    database=root/'data/native-demo.db'
    if database.is_file():result['saved']=read_records(database,stage,task_id)
    else:result['saved']={'state':'ORIGINAL_DATABASE_MISSING'}
    # No task is advanced from these projections or a caller's model judgement.
    result['next_action']={'kind':('start_existing_runtime' if not result['workbench_available'] else
                                  'configure_existing_runtime' if missing else 'use_original_workers'),
        'skill':'answer-agent-operations' if missing or not result['workbench_available'] else STAGES.get(stage,'answer-agent-pipeline')}
    return result


def execute(action, root, stage=None, task_id=None, *, client=None):
    if action=='handoff':
        if stage not in STAGES or not task_id:raise ValueError('HANDOFF_STAGE_AND_SAVED_TASK_REQUIRED')
        root=Path(root).resolve(strict=True)
        saved=read_records(root/'data/native-demo.db','delivery' if stage=='performance' else stage,task_id)
        if stage=='performance':saved.update(read_records(root/'data/native-demo.db','performance'))
        rows=[value for key,value in saved.items() if key in ('outbox','runs','source_tasks') and value]
        if not rows:raise ValueError('HANDOFF_SAVED_TASK_NOT_FOUND')
        instruction=root/'skills'/STAGES[stage]/'SKILL.md'
        if not instruction.is_file():raise ValueError('HANDOFF_STAGE_INSTRUCTION_MISSING')
        # A small, immutable projection for a fresh model context. Original
        # workers still validate the live source/version and execute each step.
        saved['stage_events']=saved.get('stage_events',[])[-6:]
        product=dict(contract_version=1,stage=stage,task_id=task_id,
            instruction_md=str(instruction),instruction_sha256=sha256(instruction.read_bytes()).hexdigest(),
            saved=saved,authoritative_database=str(root/'data/native-demo.db'),
            external_action_performed=False,records_are_delivery_proof=False,
            execution='ORIGINAL_WORKERS',resume_rule='REUSE_VALID_COMPLETED_STAGES; READ_UNKNOWN; REVALIDATE_LIVE_SOURCE')
        with closing(sqlite3.connect(str(root/'data/native-demo.db'))) as db:
            db.row_factory=sqlite3.Row
            run=db.execute('SELECT id,turn_id FROM runs WHERE id=?',(task_id,)).fetchone()
            outgoing=db.execute('SELECT message_id,run_id FROM outbox WHERE id=?',(task_id,)).fetchone()
            if outgoing and outgoing['run_id']:run=db.execute('SELECT id,turn_id FROM runs WHERE id=?',(outgoing['run_id'],)).fetchone()
            message_id=outgoing['message_id'] if outgoing else None
            if run:message_id=db.execute('SELECT message_id FROM turns WHERE id=?',(run['turn_id'],)).fetchone()[0]
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            source=db.execute('SELECT id,business_message_id FROM collector_answer_tasks WHERE id=? OR business_message_id=? ORDER BY id LIMIT 1',(task_id,message_id)).fetchone() if 'collector_answer_tasks' in tables else None
            if not source and run and 'source_question_drafts' in tables:
                components=(' OR o.draft_id IN (SELECT draft_id FROM source_question_component_drafts WHERE root_draft_id=d.draft_id)'
                    if 'source_question_component_drafts' in tables else '')
                source=db.execute('''SELECT t.id,t.business_message_id FROM operator_tasks o
                    JOIN source_question_drafts d ON (o.draft_id=d.draft_id'''+components+''')
                    JOIN collector_answer_tasks t ON t.id=d.collector_task_id WHERE o.run_id=? LIMIT 1''',(run['id'],)).fetchone()
            if source:message_id=source['business_message_id']
            ack=db.execute("SELECT id FROM outbox WHERE message_id=? AND purpose='ACK' ORDER BY rowid LIMIT 1",(message_id,)).fetchone()
            links=dict(collector_task_id=source['id'] if source else None,run_id=run['id'] if run else None,
                ack_outbox_id=ack[0] if ack else None,answers=[])
            if run:
                links['answers']=[dict(r) for r in db.execute("SELECT id AS outbox_id,run_id,state AS outbox_state FROM outbox WHERE run_id=? AND purpose IN ('ANSWER','CORRECTION')",(run['id'],))]
            elif source and 'source_question_drafts' in tables:
                components=(' OR o.draft_id IN (SELECT draft_id FROM source_question_component_drafts WHERE root_draft_id=d.draft_id)'
                    if 'source_question_component_drafts' in tables else '')
                links['answers']=[dict(r) for r in db.execute('''SELECT o.run_id,b.id AS outbox_id,b.state AS outbox_state FROM source_question_drafts d
                    JOIN operator_tasks o ON (o.draft_id=d.draft_id'''+components+''')
                    LEFT JOIN outbox b ON b.run_id=o.run_id AND b.purpose IN ('ANSWER','CORRECTION')
                    WHERE d.collector_task_id=? ORDER BY o.rowid LIMIT 40''',(source['id'],))]
            product['links']=links
        raw=json.dumps(product,ensure_ascii=False,sort_keys=True,indent=2).encode()
        if len(raw)>12000:raise ValueError('HANDOFF_PRODUCT_TOO_LARGE')
        digest=sha256(raw).hexdigest();directory=root/'data/private/stage-handoffs';directory.mkdir(parents=True,exist_ok=True)
        path=directory/(stage+'-'+digest+'.json')
        if path.exists():
            if path.read_bytes()!=raw:raise ValueError('HANDOFF_PRODUCT_CHANGED')
        else:
            with path.open('xb') as stream:stream.write(raw)
        return dict(contract_version=1,action=action,stage=stage,task_id=task_id,instruction_md=str(instruction),
            product_path=str(path),product_sha256=digest,product_bytes=len(raw),automatic_retry=False,
            external_action_performed=False,next_action=dict(kind='LOAD_CURRENT_MD_AND_PRODUCT_ONLY',execution='ORIGINAL_WORKERS'))
    client=client or WorkbenchClient()
    before=snapshot(root,stage,task_id,client=client)
    if action=='status':return before
    if action=='recover-source':
        from helpdesk.source_preparation_recovery import authorize
        from helpdesk.storage import Store
        import tomllib
        if not task_id or stage!='source-review':raise ValueError('SOURCE_RECOVERY_TASK_REQUIRED')
        with closing(Store(Path(root)/'data/native-demo.db')) as store:
            collector=tomllib.loads((Path(root)/'data/private/production/collector.local.toml').read_text(encoding='utf-8-sig'))
            latest=store.one("SELECT details FROM audit WHERE event='PERSONAL_SOURCE_UNDERSTANDING_HELD' AND json_extract(details,'$.collector_task_id')=? ORDER BY id DESC LIMIT 1",(task_id,))
            saved=store.one('SELECT state,reason FROM collector_answer_tasks WHERE id=?',(task_id,))
            if (latest and json.loads(latest[0]).get('reason')=='SOURCE_UNDERSTANDING_REQUIRES_REVIEW'
                    and json.loads(latest[0]).get('error_type')=='ValueError' and saved and saved['state']=='WAITING_MEDIA'):
                from helpdesk.source_preparation_recovery import recover_ready_media
                result=recover_ready_media(root,store,collector,task_id,client)
            elif latest and json.loads(latest[0]).get('reason') in ('SOURCE_QUESTION_TYPE_NOT_ENABLED',
                    'DEEPSEEK_SOURCE_MEDIA_RELATION_REQUIRES_REVIEW','SOURCE_REQUEST_BINDING_REQUIRED'):
                from helpdesk.personal_answer_intake import recover_captured_format
                result=recover_captured_format(store,task_id,root,actor='system:local-model-source-recovery',
                    evidence='Canonical enabled teaching modules and missing native source IDs are now included in the original one-time same-session format repair.')
            else:
                result=authorize(root,store,collector,task_id,client)
    elif action=='connect-groups':
        from helpdesk.native_group_setup import connect_groups
        result=connect_groups(root,client)
    elif action=='collect':
        # Original control owns source configuration, existing cursor and lock.
        result=client.control('collect_once')
    elif action=='resume':
        if before['missing_configuration']:
            return {**before,'automatic_retry':False}
        # Restore only previously enabled original workers; no implicit ACK or
        # answer switch, policy change, new queue or destination authorization.
        result=client.control('light_mode',False)
    elif action=='restart-configured':
        import time
        settings=json.loads((Path(root)/'data/private/production/dispatcher.local.json').read_text(encoding='utf-8-sig'))
        if settings.get('allow_pipeline_start') is not True:raise ValueError('EXPLICIT_CONFIGURED_PIPELINE_START_REQUIRED')
        client.control('light_mode',True)
        deadline=time.monotonic()+60
        while True:
            current=client.state()
            if current.get('desktop_controls',{}).get('light_mode',{}).get('mode')=='LIGHT':break
            if time.monotonic()>=deadline:raise ValueError('RESTART_WAITS_FOR_ORIGINAL_WORKERS')
            time.sleep(.25)
        if any(current.get(k,{}).get('native_call_pending') for k in ('automatic_answer','automatic_delivery')):
            raise ValueError('RESTART_NATIVE_CALL_PENDING')
        with closing(sqlite3.connect(str(Path(root)/'data/native-demo.db'))) as db:
            if db.execute("SELECT count(*) FROM outbox WHERE state='SENDING'").fetchone()[0]:
                raise ValueError('RESTART_SEND_IN_PROGRESS')
        from helpdesk.native_group_setup import restart_workbench
        restart_workbench(Path(root),client)
        result=dict(state='RESTARTED',clients_and_shared_model_untouched=True,
            next_request=dict(action='start-configured'),original_records_preserved=True)
    elif action=='start-configured':
        if before['missing_configuration']:return {**before,'automatic_retry':False}
        settings=json.loads((Path(root)/'data/private/production/dispatcher.local.json').read_text(encoding='utf-8-sig'))
        if settings.get('allow_pipeline_start') is not True:raise ValueError('EXPLICIT_CONFIGURED_PIPELINE_START_REQUIRED')
        import tomllib
        collector_config=tomllib.loads((Path(root)/'data/private/production/collector.local.toml').read_text(encoding='utf8'))
        if collector_config.get('source',{}).get('factory')=='helpdesk.native_group_scope:create_group_source':
            from helpdesk.native_group_scope import scope
            from helpdesk.wecom_native import NativeWeComTransport
            bound,_=scope(root);actual=NativeWeComTransport({},root,guard=lambda:None).main_window()
            from helpdesk.native_group_setup import restore_minimized_bound_client
            restore_minimized_bound_client(root,bound)
            if any(any(g['source_recipe']['window'].get(k)!=actual[k] for k in ('handle','process_id')) for g in bound['groups']):
                from helpdesk.native_group_setup import connect_groups
                result=connect_groups(root,client)
                return dict(contract_version=1,action=action,result=result,automatic_retry=False,
                    next_action=dict(kind='read_status',skill='answer-agent-pipeline'))
        current=client.state()
        for section,name in (('collector','collector.local.toml'),('automatic_answer','answer.local.json'),('automatic_delivery','delivery.local.json')):
            expected=sha256((Path(root)/'data/private/production'/name).read_bytes()).hexdigest()
            if current.get(section,{}).get('configuration_sha256')!=expected:
                raise ValueError('WORKBENCH_CONFIG_RESTART_REQUIRED')
        # These are the original controls; model output cannot edit configuration,
        # delivery policy, recipients, review gates or any individual task state.
        result=[]
        for control,enabled in (('light_mode',False),('ack',True),('answer',True),('paused',False),('polling',True)):
            result.append({'control':control,'result':client.control(control,enabled)})
    elif action=='inspect-send':
        if not task_id:raise ValueError('EXISTING_OUTBOX_ID_REQUIRED')
        client.state()
        result=client._request('/api/delivery/control',{'action':'inspect','outbox_id':task_id},timeout=45)
    else:raise ValueError('UNSUPPORTED_PIPELINE_ACTION')
    return {'contract_version':1,'action':action,'result':result,'automatic_retry':False,
            'next_action':{'kind':'read_status','skill':STAGES.get(stage,'answer-agent-pipeline')}}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',nargs='?',choices=ACTIONS)
    parser.add_argument('--request',type=Path,help='Bounded JSON request from a dispatcher tool; no free-form commands')
    parser.add_argument('--stage',choices=STAGES)
    parser.add_argument('--task-id',help='Existing collector task, run or Outbox ID; interpretation follows the stage')
    args=parser.parse_args()
    if args.request:
        if args.action or args.stage or args.task_id:parser.error('Use either JSON request or direct arguments')
        if args.request.stat().st_size>4096:parser.error('Request too large')
        request=json.loads(args.request.read_text(encoding='utf-8-sig'))
        if (not isinstance(request,dict) or set(request)-{'action','stage','task_id'}
                or request.get('action') not in ACTIONS
                or request.get('stage') is not None and request['stage'] not in STAGES
                or request.get('task_id') is not None and not isinstance(request['task_id'],str)):
            parser.error('Unsupported structured request')
        args.action,args.stage,args.task_id=request['action'],request.get('stage'),request.get('task_id')
    if not args.action:parser.error('Action or --request is required')
    if args.task_id and not re.fullmatch(r'[A-Za-z0-9:_-]{1,128}',args.task_id):parser.error('Invalid saved task ID')
    try:
        result=execute(args.action,workspace_root(),args.stage,args.task_id)
        print(json.dumps(result,ensure_ascii=False))
    except (OSError,ValueError,sqlite3.Error) as error:
        reason=str(error)
        if not re.fullmatch(r'[A-Z][A-Z0-9_]{1,100}',reason):reason=type(error).__name__
        from helpdesk.error_catalog import describe
        print(json.dumps({'contract_version':1,'state':'ACTION_NOT_COMPLETED','reason':reason,'diagnostic':describe(reason,args.stage),'automatic_retry':False}))
        raise SystemExit(2)


if __name__=='__main__':main()
