"""Optional Agent Desktop observation only; never headed, input or sending.

The native executable is installed privately, not a core Python dependency.
Raw trees/captures stay under data/private. They are observations, not messages
or delivery receipts. Existing WeCom delivery remains the sole sender.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from .locking import resource_lock


VERSION = '1.2.0'
APPS = {'WXWork': 'WXWork.exe', 'Weixin': 'Weixin.exe'}


class AgentDesktopObserver:
    def __init__(self, root, *, executable=None, runner=None, foreground=None):
        self.root = Path(root).resolve()
        self.executable = Path(executable or self.root /
            '.tools/agent-desktop/node_modules/agent-desktop/bin/agent-desktop-win32-x64.exe')
        self.runner = runner or subprocess.run
        self.foreground = foreground or self._foreground
        self.directory = self.root / 'data/private/agent-desktop'

    def _foreground(self):
        from .wecom_native import NativeWeComTransport
        native = NativeWeComTransport({}, self.root, guard=lambda: None).focus_window()
        return {'handle': native['handle'], 'pid': native['process_id']}

    def _run(self, command, arguments):
        if command not in ('list-windows', 'snapshot', 'screenshot'):
            raise ValueError('AGENT_DESKTOP_OBSERVATION_ONLY')
        if any(value in ('--headed', '--force', '--trace', '--screenshot') for value in arguments):
            raise ValueError('AGENT_DESKTOP_OBSERVATION_ONLY')
        if not self.executable.is_file():
            raise ValueError('AGENT_DESKTOP_NOT_INSTALLED')
        sidecar = Path(str(self.executable) + '.sha256')
        if (not sidecar.is_file() or sidecar.read_text().strip().lower() !=
                sha256(self.executable.read_bytes()).hexdigest()):
            raise ValueError('AGENT_DESKTOP_BINARY_HASH_MISMATCH')
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.directory.resolve() != self.directory:
            raise ValueError('AGENT_DESKTOP_PRIVATE_DIRECTORY_REDIRECTED')
        environment = dict(os.environ, AGENT_DESKTOP_HOME=str(self.directory / 'state'))
        result = self.runner([str(self.executable), command, *arguments],
            capture_output=True, timeout=12, shell=False, env=environment,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if len(result.stdout) > 4_000_000:
            raise ValueError('AGENT_DESKTOP_OUTPUT_TOO_LARGE')
        try:
            value = json.loads(result.stdout.decode('utf-8-sig'))
            if (value.get('version') != '2.6' or value.get('command') != command
                    or type(value.get('ok')) is not bool
                    or value['ok'] != (result.returncode == 0)):
                raise ValueError()
        except (ValueError, AttributeError, UnicodeError):
            raise ValueError('AGENT_DESKTOP_PROTOCOL_INVALID') from None
        return value

    @staticmethod
    def _nodes(tree):
        pending = [tree]; nodes = []
        while pending:
            node = pending.pop()
            if not isinstance(node, dict) or len(nodes) >= 10000:
                raise ValueError('AGENT_DESKTOP_TREE_INVALID')
            nodes.append(node)
            children = node.get('children', [])
            if not isinstance(children, list):
                raise ValueError('AGENT_DESKTOP_TREE_INVALID')
            pending.extend(children)
        return nodes

    def observe(self, *, app='WXWork', window_handle=None, capture=False):
        """Observe one unambiguous allowed app window, preserving foreground.

        No automatic restore, focus, clipboard, key, click, or fallback backend.
        A caller must still verify its own reviewed chat/Outbox identity.
        """
        if app not in APPS or type(capture) is not bool or (window_handle is not None
                and (type(window_handle) is not int or window_handle <= 0)):
            raise ValueError('AGENT_DESKTOP_TARGET_NOT_ALLOWED')
        answer = {'status': 'UNAVAILABLE', 'focus_policy': 'BACKGROUND_READ',
            'backend': 'AGENT_DESKTOP', 'automatic_retry': False,
            'activation_performed': False, 'input_performed': False,
            'chat_verified': False, 'messages_collected': False}
        with resource_lock(self.root / 'data/windows-interactive-desktop.lock', timeout=.05):
            before = self.foreground()
            try:
                inventory = self._run('list-windows', ['--app', app, '--timeout-ms', '5000'])
                if not inventory['ok']:
                    return self._error(answer, inventory)
                windows = inventory.get('data')
                if not isinstance(windows, list) or any(not isinstance(w,dict) for w in windows):
                    raise ValueError('AGENT_DESKTOP_WINDOW_LIST_INVALID')
                matches = [w for w in windows if w.get('app_name', '').casefold() == APPS[app].casefold()
                    and (window_handle is None or w.get('id') == 'w-' + str(window_handle))]
                if len(matches) != 1:
                    return self._result(answer, reason='WINDOW_NOT_FOUND' if not matches else 'WINDOW_AMBIGUOUS')
                window = matches[0]
                if (not isinstance(window.get('process_instance'), str) or not window['process_instance']
                        or type(window.get('pid')) is not int or window['pid'] <= 0
                        or not isinstance(window.get('id'), str)):
                    raise ValueError('AGENT_DESKTOP_WINDOW_IDENTITY_MISSING')
                scope = ['--app', app, '--window-id', window['id']]
                answer['window'] = window
                if window.get('minimized') is True:
                    return self._result(answer, status='FOCUS_REQUIRED', focus_policy='FOCUS_REQUIRED', reason='WINDOW_MINIMIZED')
                observed = {'inventory': inventory}
                nodes = []
                if not capture:
                    snapshot = self._run('snapshot', [*scope, '--max-depth', '8', '--timeout-ms', '5000'])
                    observed['snapshot'] = snapshot
                    if not snapshot['ok']:
                        return self._error(answer, snapshot)
                    data = snapshot.get('data', {})
                    if data.get('window', {}).get('id') != window['id']:
                        raise ValueError('AGENT_DESKTOP_SNAPSHOT_WINDOW_CHANGED')
                    nodes = self._nodes(data.get('tree'))
                    answer.update(uia_node_count=len(nodes), ref_count=data.get('ref_count', 0),
                        complete=data.get('complete') is True,
                        control_types=sorted({n.get('role', '') for n in nodes}))
                    if data.get('complete') is not True:
                        return self._result(answer, reason='ACCESSIBILITY_TREE_INCOMPLETE')
                if capture:
                    image = self.directory / (uuid4().hex + '-window.png')
                    shot = self._run('screenshot', [*scope, str(image)])
                    if not shot['ok']:
                        return self._error(answer, shot)
                    if shot.get('data', {}).get('path') != str(image) or not image.is_file():
                        raise ValueError('AGENT_DESKTOP_CAPTURE_UNCONFIRMED')
                    destination = self.directory / ('latest-' + app + '-window.png')
                    image.replace(destination)
                    answer['capture'] = dict(shot['data'], path=str(destination),
                                             sha256=sha256(destination.read_bytes()).hexdigest())
                    observed['capture'] = answer['capture']
                # Revalidate the original process instance, not just a recycled HWND.
                current = self._run('list-windows', ['--app', app, '--timeout-ms', '5000'])
                same = [w for w in current.get('data', []) if w.get('id') == window['id']] if current['ok'] else []
                if len(same) != 1 or any(same[0].get(k) != window.get(k)
                        for k in ('pid', 'process_instance', 'bounds', 'title', 'minimized')):
                    raise ValueError('AGENT_DESKTOP_WINDOW_CHANGED')
                evidence = self.directory / ('latest-' + app + '-observation.json')
                temporary = self.directory / (uuid4().hex + '-observation.tmp')
                temporary.write_text(json.dumps(observed, ensure_ascii=False), encoding='utf-8')
                temporary.replace(evidence)
                answer.update(evidence=str(evidence), evidence_sha256=sha256(evidence.read_bytes()).hexdigest(),
                              evidence_scope='LATEST_DIAGNOSTIC_ONLY')
                if len(nodes) <= 1 and not capture:
                    return self._result(answer, status='FOCUS_REQUIRED', focus_policy='FOCUS_REQUIRED', reason='UIA_CONTENT_NOT_EXPOSED')
                return self._result(answer, status='BACKGROUND_WINDOW_OBSERVED')
            except (subprocess.TimeoutExpired, TimeoutError):
                return self._result(answer, reason='AGENT_DESKTOP_TIMEOUT')
            except ValueError as error:
                answer.pop('capture', None)
                return self._result(answer, reason=str(error))
            finally:
                # Updating this same dictionary also affects early-return results.
                after = self.foreground()
                if before != after:
                    answer.clear()
                    answer.update(status='FOCUS_CHANGED', focus_policy='FOCUS_REQUIRED',
                        backend='AGENT_DESKTOP', foreground_unchanged=False, automatic_retry=False,
                        activation_performed=False, input_performed=False, chat_verified=False)
                else:
                    answer['foreground_unchanged'] = True

    @staticmethod
    def _result(answer, **changes):
        answer.update(changes)
        return answer

    @staticmethod
    def _error(answer, value):
        answer.update(reason='AGENT_DESKTOP_UPSTREAM_ERROR',
                      upstream_error_code=value.get('error', {}).get('code'))
        return answer
