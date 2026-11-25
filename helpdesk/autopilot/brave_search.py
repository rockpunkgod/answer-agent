"""One Web Search request. Keep the token local and discard search snippets."""
import json
import os
import re
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


def read_key(settings):
    try:
        return (settings.data_dir / 'brave.key').read_text(encoding='ascii').strip()
    except (OSError, UnicodeError):
        return ''


def save_key(settings, key):
    path = settings.data_dir / 'brave.key'
    if not key:
        path.unlink(missing_ok=True)
        return
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{16,256}', key):
        raise ValueError('请输入完整的 Brave Search API Key')
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(key.encode('ascii'))
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def candidates(key, query, deadline, allowed, audit):
    """Yield only reviewed sources. Keep aggregate hostname counts for the trial."""
    if not key or not query or time.monotonic() >= deadline:
        return
    params = urlencode(dict(q=query, count=10))
    req = Request('https://api.search.brave.com/res/v1/web/search?' + params,
                  headers={'Accept': 'application/json', 'X-Subscription-Token': key})
    audit.update(provider='Brave Web Search', requests=1, domains={}, results=0, allowed_results=0)
    try:
        with build_opener(_NoRedirect()).open(req, timeout=min(5, max(.1, deadline-time.monotonic()))) as response:
            data = response.read(1_000_001)
        if len(data) > 1_000_000:
            raise ValueError()
        rows = json.loads(data).get('web', {}).get('results', [])
        if not isinstance(rows, list):
            raise ValueError()
    except HTTPError as error:
        audit['http_status'] = error.code
        error.close()
        audit['error'] = 'HTTP'
        return
    except (OSError, ValueError, AttributeError, TypeError):
        audit['error'] = 'UNAVAILABLE'
        return
    urls = []
    for row in rows:
        url = row.get('url') if isinstance(row, dict) else None
        if not isinstance(url, str):
            continue
        try:
            domain = urlsplit(url).hostname
        except ValueError:
            continue
        if not domain:
            continue
        counts = audit['domains'].setdefault(domain, dict(total=0, allowed=0))
        counts['total'] += 1
        audit['results'] += 1
        if allowed(url):
            counts['allowed'] += 1
            audit['allowed_results'] += 1
            urls.append(url)
    yield from dict.fromkeys(urls)
