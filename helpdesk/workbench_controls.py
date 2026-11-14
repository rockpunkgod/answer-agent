"""Small controls over existing collector, runtimes and settings; no new queue."""
from .workflow import Workflow
from pathlib import Path
from .runtime_paths import workspace_root


ANSWER_PAUSED = 'desktop_answer_paused'
ACK_ENABLED = 'desktop_ack_enabled'


def answer_requested(store):
    row=store.one('SELECT value FROM settings WHERE key=?',(ANSWER_PAUSED,))
    return not row or row[0]!='true'


def set_ack(store, enabled):
    flow=Workflow(store)
    policy,name=flow._delivery_policy_config()
    if policy is None:
        policy={purpose:flow._delivery_mode({'purpose':purpose}) for purpose in
                ('ACK','ANSWER','CORRECTION','CLARIFICATION','REQUEST_IMAGE','PROGRESS','TEST_ANSWER')}
    flow.set_delivery_policy({**policy,'ACK':'AUTO' if enabled else 'DISABLED'},name or '桌面工作台')


def control_snapshot(server, store):
    flow=Workflow(store);policy,_=flow._delivery_policy_config()
    policy=policy or {}
    collector=server.collector_supervisor.snapshot() if server.collector_supervisor else None
    return {
        'polling':{'configured':server.collector_config is not None,
                   'enabled':bool(collector and collector['worker_alive'] and not collector.get('one_shot')),
                   'busy':bool(collector and collector['worker_alive']),
                   'state':collector['state'] if collector else 'NOT_CONFIGURED'},
        'ack':{'configured':server.automatic_delivery.enabled,'enabled':server.automatic_delivery.enabled
               and flow._delivery_mode({'purpose':'ACK'})=='AUTO'},
        'answer':{'configured':server.automatic_answer.enabled,'enabled':answer_requested(store)
                  and server.automatic_answer.enabled},
        'paused':flow._stopped(),
        'answer_delivery':flow._delivery_mode({'purpose':'ANSWER'}),
        'question_bank':server.question_bank.snapshot(store),
        'light_mode':server.light_mode.snapshot() if hasattr(server,'light_mode') else {'mode':'RUNNING','enabled':False},
    }


def apply_control(server, store, payload):
    if not isinstance(payload,dict) or not isinstance(payload.get('control'),str):
        raise ValueError('请选择有效开关')
    control=payload['control']
    if control=='light_mode':
        if set(payload)!={'control','enabled'} or type(payload['enabled']) is not bool:raise ValueError('轻量模式只接受开关值')
        return server.light_mode.control(store,payload['enabled'])
    if getattr(server,'background_paused',None) and server.background_paused.is_set() and control!='show_wecom':
        raise ValueError('当前为轻量模式，请先恢复后台')
    if control=='show_wecom':
        if set(payload)!={'control'}:raise ValueError('企业微信置前不接受目标、输入或发送参数')
        from .wecom_native import show_wecom_window
        return show_wecom_window(workspace_root())
    if control=='collect_once':
        if set(payload)!={'control'}:raise ValueError('立即采集不接受额外参数')
        if not server.collector_supervisor:raise ValueError('当前入口未配置采集器')
        return server.collector_supervisor.collect_once()
    if (set(payload)!={'control','enabled'} or type(payload['enabled']) is not bool
            or control not in ('polling','ack','answer','paused','question_bank')):
        raise ValueError('只接受已定义开关和布尔值')
    enabled=payload['enabled'];flow=Workflow(store)
    if control=='polling':
        if not server.collector_supervisor:raise ValueError('当前入口未配置采集器')
        return server.collector_supervisor.start() if enabled else server.collector_supervisor.stop()
    if control=='question_bank':
        server.question_bank.control(store,enabled)
        return {'state':'UPDATED','controls':control_snapshot(server,store)}
    if control=='ack':
        if enabled and not server.automatic_delivery.enabled:
            raise ValueError('未配置可用的企业微信发送入口，不能开启自动收到')
        set_ack(store,enabled)
        with store.transaction():
            store.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                          (ACK_ENABLED,'true' if enabled else 'false'))
    elif control=='answer':
        if enabled and not server.automatic_answer.enabled:
            raise ValueError('未配置答疑执行器，不能开启自动答疑')
        server.automatic_answer.control('resume' if enabled else 'pause')
        with store.transaction():
            store.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                          (ANSWER_PAUSED,'false' if enabled else 'true'))
    else:
        # Global resume does not silently turn independently disabled tasks on.
        if enabled:
            server.automatic_answer.control('pause')
            server.automatic_delivery.control(store,'pause')
        else:
            if answer_requested(store):server.automatic_answer.control('resume')
            server.automatic_delivery.control(store,'resume')
    return {'state':'UPDATED','controls':control_snapshot(server,store)}

