"""See and drive the workbench and the WeCom window from a phone on the same Wi-Fi (user, 11-21).

Like a remote-desktop tool cut down to one LAN and one window:
- a second web server on the LAN serves the same workbench, but every request
  needs a paired device (a one-time 6-digit code shown on this computer gives
  the phone a long random token; only its hash is stored);
- the WeCom window is captured in the background (PrintWindow, no focus taken),
  shrunk and sent as JPEG frames, the phone asking for the next one when the
  last has arrived (frame rate follows the Wi-Fi);
- taps, swipes, text and keys come back and become background clicks, wheel
  notches, characters and keys in WeCom;
- while the phone drives, the program stops its own window work ("接管"), and
  takes the window back by itself when the phone goes quiet.
"""
from hashlib import sha256
import hmac
import io
import ipaddress
import logging
import re
import secrets
import socket
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer

log = logging.getLogger('autopilot')

CODE_SECONDS = 600          # a pairing code lasts 10 minutes
CODE_TRIES = 5
HEARTBEAT_SECONDS = 45      # the phone pings every 10 s while the WeCom page is open
IDLE_SECONDS = 180          # no tap or key this long: the window goes back to the program
MAX_SECONDS = 1800          # one takeover lasts at most 30 minutes
FRAME_SECONDS = 0.2
KEYS = ('enter', 'back', 'delete', 'escape', 'home', 'end', 'down')


def _hash(token):
    return sha256(token.encode('utf-8')).hexdigest()


# ---- addresses -----------------------------------------------------------------------
VIRTUAL = re.compile(r'tun|tap|vEthernet|WSL|Docker|VMware|VirtualBox|Hyper-V|Loopback|sing|clash|tailscale|zerotier|'
                     r'radmin|hamachi|蓝牙|Bluetooth', re.I)
_addresses = (0, [])


def lan_addresses():
    """[(address, adapter)] of real Wi-Fi / Ethernet adapters a phone on the same network can reach."""
    global _addresses
    if time.time() - _addresses[0] < 60:
        return _addresses[1]
    script = ("Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
              "Where-Object { $_.PrefixOrigin -in 'Dhcp','Manual' -and $_.AddressState -eq 'Preferred' } | "
              "ForEach-Object { \"$($_.IPAddress)`t$($_.InterfaceAlias)\" }")
    found = []
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script], capture_output=True,
                             text=True, timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout
        for line in out.splitlines():
            address, _, alias = line.strip().partition('\t')
            if address and not VIRTUAL.search(alias) and _usable(address):
                found.append((address, alias))
    except (OSError, subprocess.SubprocessError):
        pass
    if not found:
        found = [(a, '') for a in _socket_addresses()]
    found.sort(key=lambda item: (not re.search(r'WLAN|Wi-?Fi|无线', item[1], re.I), not item[0].startswith('192.168.'), item[0]))
    _addresses = (time.time(), found)
    return found


def _usable(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return (address.is_private and not address.is_loopback and not address.is_link_local
            and address not in ipaddress.ip_network('198.18.0.0/15'))      # VPN / proxy tunnels


def _socket_addresses():
    found = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(('192.0.2.1', 9))      # no packet is sent; picks the outgoing interface
            found.add(probe.getsockname()[0])
    except OSError:
        pass
    return sorted(a for a in found if _usable(a))


# ---- pairing -----------------------------------------------------------------------
def new_code(store):
    code = f'{secrets.randbelow(1_000_000):06d}'
    store.put('remote:pairing', dict(hash=_hash(code), expires=time.time() + CODE_SECONDS, tries=0))
    store.event('INFO', '生成了手机配对码（10 分钟内有效）')
    return dict(code=code, expires=time.time() + CODE_SECONDS)


def pair(store, code, name):
    """A device token for a correct code (the code then stops working)."""
    pending = store.get('remote:pairing')
    if not pending or pending['expires'] < time.time():
        raise ValueError('配对码已过期，请在电脑上重新生成')
    if pending['tries'] >= CODE_TRIES:
        store.run("DELETE FROM kv WHERE key='remote:pairing'")
        raise ValueError('试错次数太多，配对码已作废，请在电脑上重新生成')
    if not hmac.compare_digest(pending['hash'], _hash(str(code).strip())):
        store.put('remote:pairing', dict(pending, tries=pending['tries'] + 1))
        raise ValueError('配对码不对')
    store.run("DELETE FROM kv WHERE key='remote:pairing'")
    token = secrets.token_urlsafe(32)
    devices = store.get('remote:devices') or {}
    name = (str(name or '').strip() or '手机')[:30]
    devices[_hash(token)] = dict(id=secrets.token_hex(4), name=name, paired_at=time.time(), last_seen=time.time())
    store.put('remote:devices', devices)
    store.event('INFO', f'手机“{name}”已配对')
    return token


def device(store, token):
    """The paired device for a token, or None."""
    if not token:
        return None
    devices = store.get('remote:devices') or {}
    found = devices.get(_hash(token))
    if found and time.time() - found.get('last_seen', 0) > 60:
        found['last_seen'] = time.time()
        store.put('remote:devices', devices)
    return found


def devices_view(store):
    return sorted((dict(id=d['id'], name=d['name'], paired_at=d['paired_at'], last_seen=d.get('last_seen'))
                   for d in (store.get('remote:devices') or {}).values()), key=lambda d: d['paired_at'])


def forget(store, device_id):
    devices = store.get('remote:devices') or {}
    kept = {k: v for k, v in devices.items() if v['id'] != device_id}
    store.put('remote:devices', kept)
    holder = store.get('remote:takeover') or {}
    if holder.get('device') == device_id:
        store.run("DELETE FROM kv WHERE key='remote:takeover'")
    store.event('INFO', '已移除一台配对的手机')


# ---- takeover ----------------------------------------------------------------------
def holding(store, now=None):
    """The takeover in force, or None once it lapsed (phone gone quiet, idle, or too long)."""
    value = store.get('remote:takeover')
    now = now or time.time()
    if not value:
        return None
    if (now - value['seen'] > HEARTBEAT_SECONDS or now - value['input'] > IDLE_SECONDS
            or now - value['since'] > MAX_SECONDS):
        return None
    return value


def lapse(store):
    """A takeover that ran out (phone closed the page, idle, too long) ends here, with a note."""
    if store.get('remote:takeover') and not holding(store):
        release(store, reason='闲置或断开，自动交还')


def take(store, who):
    now = time.time()
    current = holding(store, now)
    if current and current['device'] != who['id']:
        raise ValueError(f'“{current["name"]}”正在操作企业微信窗口')
    store.put('remote:takeover', dict(device=who['id'], name=who['name'], since=current['since'] if current else now,
                                      seen=now, input=now))
    if not current:
        store.event('INFO', f'“{who["name"]}”接管企业微信窗口，程序暂停读取和发送（闲置 {IDLE_SECONDS // 60} 分钟自动交还）')


def release(store, who=None, reason='已交还'):
    current = store.get('remote:takeover')
    if current and (who is None or current['device'] == who['id']):
        store.run("DELETE FROM kv WHERE key='remote:takeover'")
        store.event('INFO', f'“{current["name"]}”{reason}企业微信窗口，程序继续读取和发送')


def touch(store, who, typed=False):
    current = holding(store)
    if not current or current['device'] != who['id']:
        return None
    now = time.time()
    store.put('remote:takeover', dict(current, seen=now, **({'input': now} if typed else {})))
    return current


def program_yielded(store):
    """The worker has noticed the takeover and is waiting (not mid-task)."""
    value = store.get('activity:window') or {}
    return str(value.get('what', '')).startswith('手机')


# ---- the window --------------------------------------------------------------------
class Screen:
    """Background captures of the WeCom window and input into it, for the service process."""

    def __init__(self):
        self.lock = threading.Lock()
        self.window = None
        self.frame = None
        self.at = 0
        self.jpeg = {}

    def _window(self):
        if self.window is None:
            from .wecom import WeComWindow
            self.window = WeComWindow()
        return self.window

    def capture(self, width=720, quality=60):
        width = max(320, min(int(width or 720), 1600))
        with self.lock:
            if time.time() - self.at > FRAME_SECONDS or self.frame is None:
                self.frame = self._window().capture()
                self.at = time.time()
                self.jpeg = {}
            if width not in self.jpeg:
                image = self.frame.image
                if image.width > width:
                    image = image.resize((width, round(image.height * width / image.width)))
                out = io.BytesIO()
                image.save(out, 'JPEG', quality=quality, optimize=True)
                self.jpeg[width] = out.getvalue()
            return self.jpeg[width], self.frame.image.size

    def act(self, body):
        """tap / double / scroll at a fraction of the picture; text; key."""
        kind = body.get('kind')
        with self.lock:
            if self.frame is None or time.time() - self.at > 5:
                self.frame = self._window().capture()
                self.at = time.time()
            window, frame = self._window(), self.frame
            point = (max(0.0, min(float(body.get('x', 0)), 1.0)) * frame.image.width,
                     max(0.0, min(float(body.get('y', 0)), 1.0)) * frame.image.height)
            if kind in ('tap', 'double'):
                window.click(frame, point, double=kind == 'double')
            elif kind == 'scroll':
                notches = max(-15, min(int(body.get('notches', 0)), 15))
                if notches:
                    window.scroll(frame, point, notches)
            elif kind == 'text':
                text = str(body.get('text') or '')[:2000]
                if text:
                    window.type_text(text)
            elif kind == 'key':
                name = body.get('key')
                if name not in KEYS:
                    raise ValueError('不支持的按键')
                window.key(name, max(1, min(int(body.get('times', 1)), 50)))
            else:
                raise ValueError('不支持的操作')
            self.at = 0      # the next picture shows the result


# ---- the LAN listener ----------------------------------------------------------------
class Listener(threading.Thread):
    """Runs the LAN server while remote access is on; follows the setting and the port."""

    def __init__(self, api, stopping, handler_class):
        super().__init__(name='remote-listener', daemon=True)
        self.api, self.stopping, self.handler_class = api, stopping, handler_class
        self.server, self.port, self.failed = None, None, None

    def run(self):
        while not self.stopping.wait(3):
            try:
                self.follow()
            except Exception as error:
                log.warning('remote listener: %s', error)
        self.close()

    def follow(self):
        settings = self.api.settings
        wanted = settings.remote_enabled and settings.remote_port
        if self.server and (not wanted or settings.remote_port != self.port):
            self.close()
            self.api.store.event('INFO', '手机访问已关闭' if not wanted else '手机访问端口已更换')
        if wanted and not self.server:
            try:
                server = ThreadingHTTPServer(('0.0.0.0', settings.remote_port), self.handler_class)
            except OSError as error:
                if self.failed != settings.remote_port:
                    self.failed = settings.remote_port
                    self.api.store.event('WARN', f'手机访问没能打开端口 {settings.remote_port}：{error}，稍后重试')
                return
            server.daemon_threads = True
            self.server, self.port, self.failed = server, settings.remote_port, None
            threading.Thread(target=server.serve_forever, name='remote-http', daemon=True).start()
            where = '、'.join(f'http://{a}:{self.port}/' for a, _ in lan_addresses()) or f'端口 {self.port}'
            self.api.store.event('INFO', f'手机访问已打开：{where}')

    def close(self):
        if self.server:
            server, self.server = self.server, None
            server.shutdown()
            server.server_close()
