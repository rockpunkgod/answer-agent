"""Answer Autopilot entry point.

  (no args) / open      start the background service if needed and open the window
  --background          start the background service only (used at Windows login)
  service               background service: UI/API + keeps the worker alive
  run                   the worker loop itself
  status | peek | enable NAME | disable NAME | pause | resume
"""
import argparse
import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

from . import config


def setup_logging(settings, console=True):
    root = logging.getLogger('autopilot')
    root.setLevel(logging.INFO)
    if root.handlers:
        return root
    form = logging.Formatter('%(asctime)s %(levelname)s %(process)d %(threadName)s %(message)s')
    handler = RotatingFileHandler(settings.log_path, maxBytes=5_000_000, backupCount=5, encoding='utf-8', delay=True)
    handler.setFormatter(form)
    root.addHandler(handler)
    if console and sys.stderr:
        stream = logging.StreamHandler()
        stream.setFormatter(form)
        root.addHandler(stream)
    return root


def single_instance(name, settings):
    """Hold a named mutex (one per data home) for the life of the process."""
    import hashlib
    home = hashlib.sha1(str(settings.data_dir).lower().encode('utf-8')).hexdigest()[:12]
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, f'Local\\AnswerAutopilot-{name}-{home}')
    already = ctypes.windll.kernel32.GetLastError() == 183
    single_instance.handles = getattr(single_instance, 'handles', []) + [handle]
    return not already


def service_alive(settings, timeout=1.0):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{settings.web_port}/api/overview', timeout=timeout) as response:
            return response.status == 200
    except OSError:
        return False


def find_edge():
    candidates = []
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe') as key:
                    candidates.append(winreg.QueryValue(key, None))
            except OSError:
                pass
    except ImportError:
        pass
    for base in (os.environ.get('ProgramFiles(x86)'), os.environ.get('ProgramFiles'), os.environ.get('LOCALAPPDATA')):
        if base:
            candidates.append(str(Path(base) / 'Microsoft/Edge/Application/msedge.exe'))
    return next((c for c in candidates if c and Path(c).is_file()), None)


def open_window(settings):
    url = f'http://127.0.0.1:{settings.web_port}/'
    edge = find_edge()
    if edge:
        profile = settings.data_dir / 'window-profile'
        subprocess.Popen([edge, f'--app={url}', f'--user-data-dir={profile}', '--window-size=1360,900',
                          '--no-first-run', '--no-default-browser-check', '--disable-features=Translate'])
    else:
        import webbrowser
        webbrowser.open(url)


def cmd_open(settings, args):
    if not service_alive(settings):
        from .service import project_root, service_command
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        cwd = None if getattr(sys, 'frozen', False) else str(project_root())
        env = dict(os.environ, **{config.HOME_ENV: str(settings.data_dir)})
        subprocess.Popen(service_command(), cwd=cwd, env=env, creationflags=flags, close_fds=True)
        for _ in range(60):
            if service_alive(settings):
                break
            time.sleep(0.5)
    if not args.background:
        open_window(settings)
    return 0


def cmd_service(settings, args):
    if not single_instance('service', settings):
        return 0
    setup_logging(settings, console=False)
    from .service import serve
    return serve(settings)


def cmd_run(settings, args):
    if not single_instance('run', settings):
        return 0
    log = setup_logging(settings, console=not args.quiet)
    from .agent import Agent
    try:
        Agent(settings).run_forever()
    except Exception:
        log.exception('worker crashed')
        return 1
    return 0


def cmd_status(settings, args):
    from .store import Store
    store = Store(settings.db_path)
    try:
        heartbeat = settings.heartbeat_path.read_text(encoding='utf-8')
    except OSError:
        heartbeat = None
    counts = {r['status']: r['n'] for r in store.all('SELECT status, COUNT(*) n FROM questions GROUP BY status')}
    print(json.dumps(dict(home=str(settings.data_dir), service=service_alive(settings), heartbeat=heartbeat,
                          paused=store.get('paused', False), groups=store.groups(), questions=counts,
                          deepseek_key=bool(settings.deepseek_key()), page=f'http://127.0.0.1:{settings.web_port}/'),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_peek(settings, args):
    """Read the current WeCom view; clicks and sends nothing."""
    from . import vision
    from .wecom import WeComWindow
    frame = WeComWindow().capture()
    layout = vision.detect_layout(frame.image)
    print('title:', vision.read_title(frame.image, layout))
    for message in vision.parse_chat(frame.image, layout):
        print(f'{message.side:6} {message.kind:5} {message.sender!r:14} cut={message.cut} {message.text[:70]!r}')
    print('composer:', vision.composer_state(frame.image, layout))
    return 0


def cmd_switch(settings, args, enabled):
    from .store import Store
    store = Store(settings.db_path)
    store.ensure_groups(settings.groups, settings.initially_enabled)
    store.set_enabled(args.group, enabled)
    print(json.dumps(store.groups(), ensure_ascii=False, indent=2))
    return 0


def cmd_pause(settings, args, paused):
    from .store import Store
    Store(settings.db_path).put('paused', paused)
    print('paused' if paused else 'resumed')
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv == ['--background']:
        argv = ['open'] + argv
    parser = argparse.ArgumentParser(prog='AnswerAutopilot')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('open').add_argument('--background', action='store_true')
    sub.add_parser('service')
    sub.add_parser('run').add_argument('--quiet', action='store_true')
    sub.add_parser('status')
    sub.add_parser('peek')
    for name in ('enable', 'disable'):
        sub.add_parser(name).add_argument('group')
    sub.add_parser('pause')
    sub.add_parser('resume')
    args = parser.parse_args(argv)
    settings = config.load()
    handlers = dict(open=cmd_open, service=cmd_service, run=cmd_run, status=cmd_status, peek=cmd_peek)
    if args.command in handlers:
        return handlers[args.command](settings, args)
    if args.command in ('enable', 'disable'):
        return cmd_switch(settings, args, args.command == 'enable')
    return cmd_pause(settings, args, args.command == 'pause')


if __name__ == '__main__':
    sys.exit(main())
