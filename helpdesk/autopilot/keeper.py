"""Keep the outside services the answering depends on running (user, 11-21: 不能让这些关了).

The search service (zyb_search_api on 127.0.0.1:8080) and the local model
(Ollama) are separate programs nobody else restarts. The service process
checks them every 30 seconds:
- not running (port closed) -> start it;
- running but not answering for 3 checks in a row -> kill it and start again;
- 3 starts within 10 minutes and still not up -> one 报错 (mailed), keep trying every 5 minutes.
Started programs are detached: they outlive a restart or update of this program.
"""
import glob
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from urllib.parse import urlsplit

log = logging.getLogger('autopilot')

EVERY = 30
HUNG_CHECKS = 3
STARTUP_GRACE = 25
GIVE_UP_STARTS = 3
GIVE_UP_WINDOW = 600
RETRY_AFTER_GIVING_UP = 300
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
DETACHED = NO_WINDOW | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
BREAKAWAY = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0x01000000)


def _listening(host, port):
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex((host, port)) == 0


def _get_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def processes(pattern):
    """[(pid, parent pid, command line)] whose command line matches the regex."""
    script = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match $env:AP_PATTERN } | "
              "ForEach-Object { \"$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.CommandLine)\" }")
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script], capture_output=True,
                             text=True, timeout=30, env=dict(os.environ, AP_PATTERN=pattern), creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split('\t', 2)
        if len(parts) == 3 and parts[0].isdigit() and 'Get-CimInstance' not in parts[2]:
            rows.append((int(parts[0]), int(parts[1] or 0), parts[2]))
    return rows


def port_owner(port):
    """(pid, process name) listening on 127.0.0.1:port; its command line is not always readable."""
    script = ("$c = Get-NetTCPConnection -LocalPort $env:AP_PORT -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; "
              "if ($c) { $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue; \"$($c.OwningProcess)`t$($p.ProcessName)\" }")
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script], capture_output=True,
                             text=True, timeout=30, env=dict(os.environ, AP_PORT=str(port)), creationflags=NO_WINDOW).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    pid, _, name = out.partition('\t')
    return (int(pid), name.lower()) if pid.isdigit() else None


def kill(pids):
    for pid in pids:
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)], capture_output=True, timeout=30, creationflags=NO_WINDOW)


PROXY_VARIABLES = {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'}


def clean_environment():
    """This program's environment without proxy settings: the search service must reach
    Zuoyebang directly. Started from a shell that routes through an overseas proxy, it got
    HTTP 502 on every search (11-21 17:21-17:55)."""
    return {k: v for k, v in os.environ.items() if k.lower() not in PROXY_VARIABLES}


def launch(command, log_path):
    """Start a command line detached from this program, output appended to log_path."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists() and log_path.stat().st_size > 5_000_000:
        log_path.write_bytes(b'')
    stream = open(log_path, 'ab')
    try:
        stream.write(f'\n==== {time.strftime("%Y-%m-%d %H:%M:%S")} start: {command}\n'.encode('utf-8'))
        stream.flush()
        for flags in (DETACHED | BREAKAWAY, DETACHED):     # breaking out of a job may not be allowed
            try:
                # Started in the data folder: a process keeps its working folder open,
                # and one started in the program folder blocked the next install
                # (11-22 15:32, the folder could not be renamed).
                return subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        creationflags=flags, close_fds=True, env=clean_environment(),
                                        cwd=str(log_path.parent)).pid
            except OSError:
                if flags == DETACHED:
                    raise
    finally:
        stream.close()


# ---- the search service ------------------------------------------------------------
def search_python():
    """A windowless Python that has zyb_search_api installed."""
    candidates = []
    for name in ('pythonw', 'python', 'python3'):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found).with_name('pythonw.exe'))
    base = os.environ.get('LOCALAPPDATA') or ''
    for pattern in (os.path.join(base, 'Programs', 'Python', 'Python3*', 'pythonw.exe'), r'C:\Python3*\pythonw.exe',
                    r'C:\Program Files\Python3*\pythonw.exe'):
        candidates += [Path(p) for p in sorted(glob.glob(pattern), reverse=True)]
    for python in candidates:
        if python.is_file() and (python.parent / 'Lib' / 'site-packages' / 'zyb_search_api' / '__init__.py').is_file():
            return python
    return None


class Search:
    name, label, port = 'search', '搜题服务', 8080
    pattern = r'zyb_search_api'
    owners = ('python', 'pythonw', 'python3')

    def __init__(self, settings):
        self.settings = settings

    def wanted(self):
        return self.settings.zyb_enabled

    def check(self):
        """'ok' / 'down' (nothing listening) / 'hung' (listening, not answering) / 'other' (something else on the port)."""
        try:
            value = _get_json(f'http://127.0.0.1:{self.port}/healthz')
            return 'ok' if value.get('status') == 'ok' else 'other'
        except (OSError, ValueError):
            return 'hung' if _listening('127.0.0.1', self.port) else 'down'

    def command(self, store):
        custom = (self.settings.zyb_service_command or '').strip()
        if custom:
            return custom
        python = search_python()
        if python is None:
            raise RuntimeError('没找到装了 zyb_search_api 的 Python（pip install 后重试，或在设置里填搜题服务启动命令）')
        return subprocess.list2cmdline([str(python), '-m', 'zyb_search_api', '--host', '127.0.0.1', '--port', str(self.port)])

    def learn(self, store):
        pass


# ---- the local model (Ollama) --------------------------------------------------------
class Ollama:
    name, label = 'ollama', '本地模型服务（Ollama）'
    owners = ('ollama',)
    pattern = r'ollama(\.exe)?"?\s+serve'

    def __init__(self, settings):
        self.settings = settings
        parts = urlsplit(settings.local_model_url or 'http://127.0.0.1:11434')
        self.host, self.port = parts.hostname or '127.0.0.1', parts.port or 11434

    def wanted(self):
        return (self.settings.local_intent_enabled or self.settings.semantic_review_enabled) and self.host in ('127.0.0.1', 'localhost')

    def check(self):
        try:
            value = _get_json(f'http://{self.host}:{self.port}/api/tags')
            return 'ok' if isinstance(value, dict) and 'models' in value else 'other'
        except (OSError, ValueError):
            return 'hung' if _listening(self.host, self.port) else 'down'

    def learn(self, store):
        """Remember how the running Ollama was started: a start script sets its model folder and limits."""
        if (store.get('keeper:ollama_learned_at') or 0) > time.time() - 3600:
            return
        store.put('keeper:ollama_learned_at', time.time())
        rows = processes(self.pattern)
        if not rows:
            return
        pid, parent, line = rows[0]
        command = line
        for spid, _, sline in processes(r'-File\s+.*\.ps1'):
            found = re.search(r'-File\s+(?:"([^"]+\.ps1)"|(\S+\.ps1))', sline, re.I)
            if spid == parent and found:
                command = subprocess.list2cmdline(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                                                   '-WindowStyle', 'Hidden', '-File', found[1] or found[2]])
                break
        store.put('keeper:ollama_command', command)

    def command(self, store):
        custom = (self.settings.local_model_start_command or '').strip()
        if custom:
            return custom
        learned = store.get('keeper:ollama_command')
        if learned:
            return learned
        base = os.environ.get('LOCALAPPDATA') or ''
        app = Path(base) / 'Programs' / 'Ollama' / 'ollama app.exe'
        if app.is_file():
            return subprocess.list2cmdline([str(app)])
        found = shutil.which('ollama')
        if found:
            return subprocess.list2cmdline([found, 'serve'])
        raise RuntimeError('不知道 Ollama 怎么启动（没见过它运行，也没找到安装）；请在设置里填 Ollama 启动命令')


class Keeper(threading.Thread):
    def __init__(self, api, stopping, every=EVERY):
        super().__init__(name='keeper', daemon=True)
        self.api, self.stopping, self.every = api, stopping, every
        self.state = {}

    def run(self):
        while not self.stopping.wait(self.every):
            try:
                self.tick()
            except Exception as error:      # never stops the service
                log.warning('keeper: %s', error)

    def tick(self, now=None):
        settings, store = self.api.settings, self.api.store
        if not getattr(settings, 'keep_services', True):
            return
        for service in (Search(settings), Ollama(settings)):
            if service.wanted():
                self.look_after(service, store, now or time.time())

    def look_after(self, service, store, now):
        s = self.state.setdefault(service.name, dict(seen_ok=False, hung=0, starts=[], started_at=0, reported=False))
        status = service.check()
        if status == 'ok':
            if s['reported']:
                store.event('INFO', f'{service.label}恢复正常')
            s.update(seen_ok=True, hung=0, starts=[], reported=False)
            try:
                service.learn(store)
            except Exception as error:
                log.warning('keeper: learning %s: %s', service.name, error)
            return
        if status == 'other':
            if not s.get('other'):
                s['other'] = True
                store.event('WARN', f'{service.label}的端口上是别的程序（健康检查对不上），没有去动它')
            return
        s['other'] = False
        if now - s['started_at'] < STARTUP_GRACE:
            return                                        # just started: give it time to come up
        s['starts'] = [t for t in s['starts'] if now - t < GIVE_UP_WINDOW]
        if s['reported'] and s['starts'] and now - s['starts'][-1] < RETRY_AFTER_GIVING_UP:
            return
        if status == 'hung':
            s['hung'] += 1
            if s['hung'] < HUNG_CHECKS:
                return
            # The listener first: a process started elsewhere may hide its command line.
            stuck = {pid for pid, _, _ in processes(service.pattern)}
            owner = port_owner(service.port)
            if owner and owner[1] in service.owners:
                stuck.add(owner[0])
            kill(sorted(stuck))
            reason = f'{service.label}有 {HUNG_CHECKS} 次检查没有响应（端口开着），已强制重启'
        elif s['seen_ok']:
            reason = f'{service.label}停了（端口没人监听），已自动重启'
        else:
            reason = None                                  # not running when this program came up: a routine start
        s['hung'] = 0
        try:
            command = service.command(store)
            pid = launch(command, self.api.settings.data_dir / f'{service.name}-service.log')
        except Exception as error:
            command, pid, failure = None, None, f'{type(error).__name__}: {error}'
        else:
            failure = None
        s['started_at'] = now
        s['starts'].append(now)
        if failure is None:
            if reason:
                store.event('WARN', f'{reason}（PID {pid}）')
            else:
                store.event('INFO', f'{service.label}没在运行，已启动（PID {pid}）')
        # The starts before this one all came to nothing: say so once, keep trying.
        if (failure or len(s['starts']) > GIVE_UP_STARTS) and not s['reported']:
            s['reported'] = True
            store.event('ERROR', f'{service.label}自动重启 {len(s["starts"])} 次仍起不来：'
                                 + (failure or f'启动后检查仍是“{status}”') + (f'；启动命令：{command}' if command else '')
                                 + f'；日志：{self.api.settings.data_dir / (service.name + "-service.log")}。之后每 5 分钟再试')
