"""Single-workspace startup over the existing workbench, not another daemon."""
import argparse
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import urlopen

from helpdesk.runtime_paths import workspace_root

ROOT = workspace_root()
PRIVATE = ROOT / 'data/private/production'


def zyb_health(port):
    try:
        with urlopen('http://127.0.0.1:'+str(port)+'/healthz', timeout=2) as response:
            value = json.load(response)
        return value if value == {'status':'ok', 'protocolVersion':'14.53.0'} else None
    except (OSError, ValueError):
        return None


def ensure_zyb_service():
    from helpdesk.zyb_search import ZybConfig
    from helpdesk.locking import resource_lock
    config = ZybConfig.load()
    if not config.enabled:
        return dict(state='DISABLED', started=False)
    port = urlsplit(config.endpoint).port
    PRIVATE.mkdir(parents=True, exist_ok=True)
    with resource_lock(PRIVATE/'zyb-start.lock', timeout=.1):
        with socket.socket() as sock:
            occupied = sock.connect_ex(('127.0.0.1',port)) == 0
        if occupied:
            health = zyb_health(port)
            if not health:
                raise ValueError('ZYB_PORT_SERVICE_NOT_VERIFIED')
            return dict(state='RUNNING', started=False, port=port, health=health)
        from importlib.util import find_spec
        if find_spec('zyb_search_api') is None:
            raise ValueError('ZYB_SEARCH_API_PACKAGE_NOT_INSTALLED')
        with (PRIVATE/'zyb-service.log').open('ab') as output, (PRIVATE/'zyb-service-error.log').open('ab') as error:
            child = subprocess.Popen([sys.executable,'-u','-X','utf8','-B','-m','zyb_search_api',
                '--host','127.0.0.1','--port',str(port)],cwd=ROOT,stdout=output,stderr=error,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        (PRIVATE/'zyb-process.local.json').write_text(json.dumps(dict(process_id=child.pid,port=port,
            bind='127.0.0.1',started_at=time.time())),encoding='utf8')
        for _ in range(20):
            if child.poll() is not None:
                raise ValueError('ZYB_SERVICE_EXITED')
            health = zyb_health(port)
            if health:
                return dict(state='RUNNING', started=True, process_id=child.pid, port=port, health=health)
            time.sleep(.2)
        raise ValueError('ZYB_SERVICE_START_NOT_CONFIRMED_NO_AUTOMATIC_RESTART')


def server_arguments():
    # Reuse the original database; incomplete source/binding configuration never
    # falls back to the former personal-WeChat automation or another database.
    arguments = ['--port','8768','--db','data/native-demo.db', '--processing-mode','ACK_ONLY','--enable-performance','--start-paused']
    paths = {'collector-config':'collector.local.toml', 'automatic-delivery-config':'delivery.local.json',
             'automatic-answer-config':'answer.local.json'}
    configured = [(PRIVATE/name).is_file() for name in paths.values()]
    if any(configured) and not all(configured):
        raise ValueError('PRODUCTION_CONFIGURATION_INCOMPLETE')
    ready = all(configured)
    if ready:
        for flag, name in paths.items(): arguments.extend(['--'+flag, 'data/private/production/'+name])
        arguments.append('--auto-start-collector')
    with socket.socket() as sock:
        occupied = sock.connect_ex(('127.0.0.1',8768)) == 0
    if occupied:
        with urlopen('http://127.0.0.1:8768/api/state', timeout=5) as response:
            state = json.load(response)
        if state.get('application') != 'wecom-english-helpdesk':
            raise ValueError('WORKBENCH_PORT_ALREADY_IN_USE')
        requested = PRIVATE/'collector.local.toml'
        from hashlib import sha256
        if ready and state.get('collector',{}).get('configuration_sha256') != sha256(requested.read_bytes()).hexdigest():
            raise ValueError('RUNNING_WORKBENCH_CONFIGURATION_DIFFERS')
    return dict(existing=occupied, arguments=arguments, source_configured=ready)


def status():
    workbench = server_arguments()
    from helpdesk.wecom_native import NativeWeComTransport
    try:
        client = NativeWeComTransport({}, ROOT, guard=lambda: None).main_window()
        wecom = dict(state='PROCESS_PRESENT', process_id=client['process_id'],
                     handle=client['handle'], login_verified=False)
    except (OSError, ValueError):
        wecom = dict(state='CLIENT_UNAVAILABLE', login_verified=False)
    from helpdesk.zyb_search import ZybConfig
    config = ZybConfig.load()
    zyb = dict(enabled=config.enabled, health=zyb_health(urlsplit(config.endpoint).port) if config.enabled else None,
               restricted_to_reviewed_images=config.authorized_image_sha256 is not None)
    return dict(input_environment='WINDOWS', workbench=workbench, wecom=wecom, zyb=zyb,
                background_interaction_verified=False)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('action', choices=('status','server-arguments','start-zyb'))
    args=parser.parse_args()
    try:
        value = {'server-arguments':server_arguments, 'status':status, 'start-zyb':ensure_zyb_service}[args.action]()
        print(json.dumps(value,ensure_ascii=False))
    except Exception as error:
        reason=str(error)
        if not reason.isascii() or not reason.replace('_','').isalnum():reason=type(error).__name__
        print(json.dumps(dict(state='ACTION_NOT_COMPLETED',reason=reason,automatic_retry=False)))
        raise SystemExit(1)


if __name__=='__main__':main()
