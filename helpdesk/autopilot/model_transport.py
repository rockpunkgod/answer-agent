"""Transport for the two hosted model completion endpoints."""
import urllib.request
from urllib.parse import urlsplit


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def open_completion(request, timeout, settings, *, official_vision=False):
    port = settings.model_proxy_port
    target = urlsplit(request.full_url)
    if official_vision:
        if (target.scheme, target.netloc) != ('https', 'api.deepseek.com'):
            raise ValueError('作文原图只能发给官方 DeepSeek')
        if not port:
            return urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout)
    if not port or (target.scheme, target.netloc) not in (
        ('https', 'api.deepseek.com'), ('https', 'maas-api.unisound.com'),
    ):
        return urllib.request.urlopen(request, timeout=timeout)
    # Explicit HTTPS CONNECT retains the destination's hostname and normal TLS checks.
    request.add_unredirected_header('Host', target.netloc)
    request.set_proxy(f'127.0.0.1:{port}', 'http')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(request, timeout=timeout)
