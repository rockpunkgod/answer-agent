"""Restricted WeCom CLI sharing the business MCP implementation."""
import argparse
from copy import deepcopy
from hashlib import sha256
import math
import os
import re
import tempfile
import json
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from helpdesk.wecom_tools import WeComTools


SUCCESS_STATUSES={
    'show-window':{'WINDOW_ACTIVATED_CHAT_NOT_YET_VERIFIED'},
    'activate-window':{'WINDOW_ACTIVATED_CHAT_NOT_YET_VERIFIED'},
    'renew':{'READ_ONLY_SESSION_RENEWED'},
    'state':{'VERIFIED_CURRENT_CHAT'},'controls':{'OK'},'chats':{'OK'},
    'open':{'ALREADY_OPEN'},'messages':{'OK'},'image':{'INVOKED_UNVERIFIED'},
    'attachment':{'EXISTING_ORIGINAL_VERIFIED'},'prepare':{'PREPARED_VERIFIED'},
    'send':{'SENT_UI_CONFIRMED'},'receipt':{'HISTORICAL_TEXT_VERIFIED'},
    'poll':{'OBSERVATIONS_SAVED','NO_NEW_OBSERVATIONS'},
    'baseline':{'OBSERVATIONS_SAVED','NO_NEW_OBSERVATIONS'},
    'watch':{'OBSERVATIONS_SAVED','NO_NEW_OBSERVATIONS'},
    'history':{'HISTORY_VIEW_CHANGED','HISTORY_VIEW_UNCHANGED'},
    'save-image':{'ORIGINAL_SAVED'},
    'search':{'OPENED_VERIFIED'},
    'scan':{'OK','NO_VISIBLE_TEXT_CANDIDATES'},
    'ack-status':{'OK'},
    'ack-tick':{'SENT_UI_CONFIRMED','IDLE'},
    'ack-retry':{'RETRY_SCHEDULED'},
    'repair-draft':{'RETRY_SCHEDULED'},
    'repair-source-check':{'RETRY_SCHEDULED'},
    'resolve-unsubmitted':{'FAILED'},
    'background':{'BACKGROUND_WINDOW_OBSERVED'},
}
for _operation in ('poll','watch'):
    SUCCESS_STATUSES[_operation].add('NO_VISIBLE_TEXT_CANDIDATES')
SUCCESS_STATUSES['controls'].add('BACKGROUND_WINDOW_OBSERVED')


def group_ack(args):
    """Existing runtime only: no recipient input, new source, migration or teaching."""
    from contextlib import closing
    import sqlite3
    import tomllib
    from helpdesk.storage import Store
    from helpdesk.automatic_delivery_runtime import AutomaticDeliveryRuntime
    if not args.delivery_config or args.session:
        raise ValueError("Explicit native ACK configuration required; test session is not a group recipe")
    repair=args.operation in ('repair-draft','resolve-unsubmitted','repair-source-check')
    if repair and (not args.enable_input or args.enable_send):
        return {'status':'UNAVAILABLE','reason':'REPAIR_REQUIRES_VIEWPORT_INPUT_WITH_SENDING_DISABLED','automatic_retry':False}
    if args.operation in ('ack-tick','ack-retry') and not (args.enable_input and args.enable_send):
        return {'status':'UNAVAILABLE', 'reason':'SEND_DISABLED', 'automatic_retry':False}
    database = args.database.resolve(strict=True)
    source = tomllib.loads(args.collector_config.read_text(encoding='utf-8')) if args.collector_config else None
    if source and Path(source.get('collector', {}).get('business_database', '')).resolve() != database:
        raise ValueError("Collector and sender business database must match")
    if args.operation in ('ack-tick','ack-retry','repair-draft','resolve-unsubmitted','repair-source-check') and (not source or source.get('collector', {}).get('processing_mode') != 'ACK_ONLY'):
        return {'status':'UNAVAILABLE', 'reason':'ACK_ONLY_COLLECTOR_CONFIGURATION_REQUIRED', 'automatic_retry':False}
    runtime = AutomaticDeliveryRuntime(database, args.delivery_config, collector_config=source)
    if (runtime.desktop_config or {}).get('backend') != ('NATIVE_GROUP' if repair else 'NATIVE_ACK'):
        raise ValueError("This command requires the ACK-only native group backend")
    # Status is read-only; tick refuses old schemas instead of silently migrating
    # an operator's business database without its required backup.
    store = Store.__new__(Store)
    store.path = str(database)
    store.connection = sqlite3.connect(database.as_uri()+'?mode=ro', uri=True, isolation_level=None)
    store.connection.row_factory = sqlite3.Row
    with closing(store):
        version = store.one('SELECT MAX(version) FROM schema_migrations')[0]
        if version != 7:
            return {'status':'UNAVAILABLE', 'reason':'BACKUP_AND_MIGRATION_REQUIRED', 'automatic_retry':False}
        if args.operation == 'ack-status':
            state = runtime.snapshot(store)
            result = {k: state[k] for k in ('enabled','paused','desktop_backend','allowed_purposes',
                      'live_validation','real_confirmed_tasks','error_type')}
            pending = "purpose='ACK' AND state IN ('PENDING','SENDING','SEND_UNKNOWN','FAILED')"
            count = store.one('SELECT COUNT(*) FROM outbox WHERE '+pending)[0]
            rows = store.all('''SELECT o.id AS task_id,o.state,o.last_error,b.group_key,
                        b.student_key,b.display_name AS student_name
                        FROM outbox o LEFT JOIN bindings b ON b.id=o.binding_id
                        WHERE o.'''+pending+''' ORDER BY CASE state WHEN 'SEND_UNKNOWN' THEN 0
                        WHEN 'SENDING' THEN 1 ELSE 2 END,o.created_at,o.rowid LIMIT 20''')
            groups = runtime.desktop_config.get('groups', [])
            tasks = [dict(row, within_configured_targets=any(g['group_key']==row['group_key']
                          and row['student_key'] in g['student_keys'] for g in groups)) for row in rows]
            return {'status':'OK', 'scope':'EXISTING_OUTBOX_ONLY', 'runtime':result,
                    'ack_tasks':tasks, 'ack_task_count':count, 'truncated':count>len(tasks),
                    'continuous_collection_verified':False}
    if repair:
        from helpdesk.delivery_batches import part_bound
        from helpdesk.locking import resource_lock
        def repaired(engine):
            if args.operation=='repair-source-check':
                return engine.repair_local_source_preflight(args.outbox_id,actor='local-operator:wecom-cli',evidence=args.evidence)
            if args.operation=='resolve-unsubmitted':
                return engine.flow.resolve_native_unsubmitted(args.outbox_id,actor='local-operator:wecom-cli: '+args.evidence)
            row=engine.store.one('SELECT * FROM outbox WHERE id=?',(args.outbox_id,))
            if not row or row['state']!='FAILED':raise ValueError('ONLY_FAILED_UNSUBMITTED_DRAFT_CAN_BE_REPAIRED')
            bound=part_bound(engine.store,row,engine.flow._bound(row)) if row['purpose']!='ACK' else engine.flow._bound(row)
            with resource_lock(engine.flow.desktop.lock_path):
                if not engine.flow.desktop._reviewed_draft(bound):
                    engine.flow.desktop.review_unsubmitted_draft(bound,actor='local-operator:wecom-cli',evidence=args.evidence)
                return engine.retry_preflight(args.outbox_id,actor='local-operator:wecom-cli',evidence=args.evidence)
        result=runtime._execute(repaired)
    else:result = (runtime._execute(lambda engine:engine.retry_preflight(args.outbox_id,
        actor='local-operator:wecom-cli',evidence=args.evidence)) if args.operation=='ack-retry' else runtime.tick())
    return {'status':result['state'], 'scope':'EXISTING_OUTBOX_ONLY', 'result':result,
            'automatic_retry':False}


def renew_read_only_session(args):
    """Extend only an unchanged reviewed read target, never rehash or authorize input."""
    if args.session is None or args.enable_input or args.enable_send:
        raise ValueError('READ_ONLY_RENEWAL_REQUIRED')
    path=args.session.resolve(strict=True)
    original=path.read_bytes()
    session=json.loads(original.decode('utf-8-sig'))
    if (session.get('scope')!='REVIEWED_GROUP_READ_ONLY'
            or session.get('allow_send') is not False
            or session.get('backend','NATIVE')!='NATIVE'):
        raise ValueError('READ_ONLY_NATIVE_GROUP_REQUIRED')
    proposed=deepcopy(session)
    pin=proposed.get('pin',{})
    expires=pin.get('expires_at')
    if type(expires) not in (int,float) or not math.isfinite(expires):
        raise ValueError('SESSION_EXPIRY_INVALID')
    pin['expires_at']=time.time()+600
    # No activation, clicks, clipboard or changed hashes. All existing visual,
    # process, geometry and exact group configuration checks still run.
    service=WeComTools(args.database,session=proposed,allow_input=False,allow_send=False)
    state=service.call('get_chat_state')
    if (state.get('status')!='VERIFIED_CURRENT_CHAT'
            or state.get('chat_id')!=session.get('target_key')
            or state.get('display_name')!=session.get('display_name')):
        reason=state.get('reason')
        raise ValueError(reason if isinstance(reason,str) and re.fullmatch(r'[A-Z0-9_]{1,120}',reason) else 'CURRENT_CHAT_NOT_VERIFIED')
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,
                prefix=path.name+'.',suffix='.tmp',delete=False) as stream:
            temporary=Path(stream.name)
            json.dump(proposed,stream,ensure_ascii=False,indent=2)
            stream.flush();os.fsync(stream.fileno())
        if path.read_bytes()!=original:
            raise ValueError('SESSION_CHANGED_DURING_VERIFICATION')
        os.replace(temporary,path)
    finally:
        if temporary is not None and temporary.exists():temporary.unlink()
    return {'status':'READ_ONLY_SESSION_RENEWED','chat_id':session['target_key'],
            'previous_expires_at':expires,'expires_at':pin['expires_at'],
            'previous_session_sha256':sha256(original).hexdigest(),
            'template_changed':False,'input_performed':False,'send_enabled':False,
            'automatic_ack_eligible':False}


def main(argv=None):
    # JSON consumers use UTF-8 even when Windows redirects stdout as GBK.
    # A successful read/send must not become an apparent failure at printing.
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path)
    parser.add_argument('--session',type=Path)
    parser.add_argument('--delivery-config',type=Path)
    parser.add_argument('--collector-config',type=Path)
    parser.add_argument('--enable-input',action='store_true')
    parser.add_argument('--enable-send',action='store_true')
    parser.add_argument('--background-read',action='store_true',
                        help='Agent Desktop headless observation only; never activate or fall back to input')
    sub=parser.add_subparsers(dest='operation',required=True)
    for name in ('state','controls','chats','ack-status','ack-tick','background'):
        sub.add_parser(name)
    retry=sub.add_parser('ack-retry',help='Schedule one proven-unsubmitted ACK after control repair; never sends')
    retry.add_argument('outbox_id');retry.add_argument('--evidence',required=True)
    repair=sub.add_parser('repair-draft',help='Read back one failed native draft and schedule its original retry; never types or sends')
    repair.add_argument('outbox_id');repair.add_argument('--evidence',required=True)
    source_repair=sub.add_parser('repair-source-check',help='Revalidate one proven local SOURCE stop before any client input; never sends')
    source_repair.add_argument('outbox_id');source_repair.add_argument('--evidence',required=True)
    negative=sub.add_parser('resolve-unsubmitted',help='Explicit forensic proof of a preparation-only exception; never retries or sends')
    negative.add_argument('outbox_id');negative.add_argument('--evidence',required=True)
    for name,key in (('open','chat_id'),('messages','chat_id'),('image','message_id'),
                     ('attachment','message_id'),('prepare','outbox_id'),('send','outbox_id'),('receipt','outbox_id')):
        sub.add_parser(name).add_argument(key)
    sub.add_parser('activate-window',help='Activate only the bound WXWork main window; chat verification stays separate')
    sub.add_parser('show-window',help='Explicitly foreground the unique current WeCom window; no chat input or send')
    sub.add_parser('renew',help='Reverify unchanged native read-only group pin; no inputs')
    sub.add_parser('poll').add_argument('chat_id')
    sub.add_parser('baseline',help='Establish current visible text as history; never sends').add_argument('chat_id')
    sub.add_parser('history').add_argument('chat_id')
    sub.add_parser('save-image').add_argument('message_id')
    sub.add_parser('search').add_argument('chat_id')
    sub.add_parser('scan').add_argument('chat_id')
    watch=sub.add_parser('watch',help='Bounded reviewed-visible observations only; never sends')
    watch.add_argument('chat_id')
    watch.add_argument('--iterations',type=int,default=10)
    watch.add_argument('--interval',type=float,default=5)
    args=parser.parse_args(argv)
    if args.operation!='show-window' and args.database is None:
        parser.error('--database is required for business operations')
    if args.operation=='show-window':
        if args.background_read or args.enable_send or args.session:
            parser.error('show-window only brings WeCom forward; no session, background or send flags')
        from helpdesk.wecom_native import show_wecom_window
        try:
            result=show_wecom_window(ROOT)
        except Exception as error:
            reason=str(error) if isinstance(error,ValueError) and re.fullmatch(r'[A-Z0-9_]{1,120}',str(error)) else 'WECOM_ACTIVATION_UNCONFIRMED'
            result={'status':'UNAVAILABLE','reason':reason,'automatic_retry':False}
        print(json.dumps(result,ensure_ascii=False))
        return 0 if result.get('status') in SUCCESS_STATUSES['show-window'] else 2
    if (args.background_read or args.operation=='background') and (args.enable_input or args.enable_send):
        parser.error('background reading cannot enable input or sending')
    if args.background_read and args.operation not in ('state','controls','chats','open','background'):
        parser.error('background reading supports state, controls, chats, open and background only')
    if args.enable_send and not args.enable_input:
        parser.error('--enable-send requires --enable-input')
    if args.operation=='watch' and (not 1<=args.iterations<=1000 or not 1<=args.interval<=60):
        parser.error('watch requires 1..1000 iterations and 1..60 seconds interval')
    if args.operation in ('ack-status','ack-tick','ack-retry','repair-draft','resolve-unsubmitted','repair-source-check'):
        try:
            result=group_ack(args)
        except KeyboardInterrupt:
            result={'status':'STOPPED','automatic_retry':False}
        except Exception as error:
            reason=str(error)
            result={'status':'UNAVAILABLE','reason':reason if args.operation in ('repair-draft','resolve-unsubmitted','repair-source-check')
                and re.fullmatch('[A-Z][A-Z0-9_]{1,100}',reason) else 'GROUP_ACK_CONFIGURATION_OR_DATABASE_UNAVAILABLE',
                'automatic_retry':False}
        print(json.dumps(result,ensure_ascii=False))
        return 0 if result.get('status') in SUCCESS_STATUSES[args.operation] else 2
    if args.operation=='renew':
        try:
            result=renew_read_only_session(args)
        except Exception as exc:
            reason=str(exc) if isinstance(exc,ValueError) and re.fullmatch(r'[A-Z0-9_]{1,120}',str(exc)) else 'READ_ONLY_SESSION_RENEWAL_NOT_VERIFIED'
            result={'status':'UNAVAILABLE','reason':reason,'automatic_retry':False}
        print(json.dumps(result,ensure_ascii=False))
        return 0 if result['status']=='READ_ONLY_SESSION_RENEWED' else 2
    operation={'activate-window':'activate_window','state':'get_chat_state','controls':'inspect_controls','chats':'list_chats','background':'observe_background',
        'open':'open_chat','messages':'get_messages','image':'open_image',
        'attachment':'download_attachment','prepare':'prepare_reply','send':'send_reply','receipt':'verify_reply',
        'poll':'poll_messages','baseline':'poll_messages','watch':'poll_messages','history':'history_page','save-image':'save_open_image',
        'search':'search_chat','scan':'scan_messages'}[args.operation]
    try:
        session=json.loads(args.session.read_text(encoding='utf-8-sig')) if args.session else None
        service=WeComTools(args.database,session=session,allow_input=args.enable_input,allow_send=args.enable_send,
                          background_read=args.background_read or args.operation=='background')
        arguments={key:getattr(args,key) for key in ('chat_id','message_id','outbox_id') if hasattr(args,key)}
        if args.operation=='baseline':arguments['reset_baseline']=True
        count=args.iterations if args.operation=='watch' else 1
        for index in range(count):
            result=service.call(operation,**arguments)
            if args.operation=='watch':
                print(json.dumps(result,ensure_ascii=False),flush=True)
                if result.get('status') not in SUCCESS_STATUSES['watch']:return 2
                if index+1<count:time.sleep(args.interval)
        if args.operation=='watch':return 0
    except KeyboardInterrupt:
        print(json.dumps({'status':'STOPPED','automatic_retry':False}),flush=True)
        return 130
    except Exception:
        result={'status':'UNAVAILABLE','reason':'CLI_CONFIGURATION_UNAVAILABLE','automatic_retry':False}
    # stdout is the explicit private command result, not an ordinary log.
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result.get('status') in SUCCESS_STATUSES[args.operation] else 2


if __name__=='__main__':
    raise SystemExit(main())
