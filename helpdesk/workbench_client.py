"""Local workbench client shared by the desktop window and manual command."""
import json
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from urllib.error import HTTPError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class WorkbenchClient:
    def __init__(self, url='http://127.0.0.1:8768', *, opener=None):
        parsed = urlsplit(url)
        if (parsed.scheme != 'http' or parsed.hostname != '127.0.0.1'
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ('', '/') or not parsed.port):
            raise ValueError('工作台地址必须为 http://127.0.0.1:端口')
        self.url = f'http://127.0.0.1:{parsed.port}'
        self.opener = opener or build_opener(ProxyHandler({}), NoRedirect())
        self.token = None

    def _request(self, path, payload=None,*,timeout=8):
        body = None if payload is None else json.dumps(payload).encode()
        headers = {'Accept': 'application/json'}
        if body is not None:
            headers.update({'Content-Type': 'application/json', 'Origin': self.url,
                            'X-CSRF-Token': self.token or ''})
        request = Request(self.url + path, data=body, headers=headers)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return json.loads(response.read(2_000_000))
        except HTTPError as error:
            try:
                reason = json.loads(error.read(4096)).get('error', '操作失败')
            except (ValueError, UnicodeError):
                reason = '操作失败'
            raise ValueError(reason) from None

    def state(self):
        result = self._request('/api/state')
        if result.get('application') != 'wecom-english-helpdesk' or not result.get('csrf_token'):
            raise ValueError('该端口不是本项目工作台')
        self.token = result['csrf_token']
        return result

    def control(self, control, enabled=None):
        if not self.token:
            self.state()
        payload = {'control': control}
        if enabled is not None:
            payload['enabled'] = enabled
        # Never automatically retry a command whose response was lost.
        return self._request('/api/control', payload)
