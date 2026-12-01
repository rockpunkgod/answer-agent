"""Youdao handwriting erasure fallback; keep the student's original intact.

Protocol: https://ai.youdao.com/DOCSIRMA/html/learn/api/sjsxtcc/index.html
"""
import base64
from hashlib import sha256
import http.client
import io
import json
import os
from pathlib import Path
import time
from urllib.parse import urlencode
from uuid import uuid4

from .locking import resource_lock
from .zyb_search_journal import _save


def credentials(settings):
    path = settings.data_dir / 'youdao.key'
    value = json.loads(path.read_text(encoding='utf8')) if path.is_file() else {}
    key = value.get('app_key') or os.environ.get('YOUDAO_ERASE_APP_KEY', '')
    secret = value.get('app_secret') or os.environ.get('YOUDAO_ERASE_APP_SECRET', '')
    return key, secret


def credential_status(settings):
    try:
        key, secret = credentials(settings)
        return dict(youdao_configured=bool(key and secret), youdao_key_hint='…' + key[-4:] if key else '')
    except (ValueError, OSError):
        return dict(youdao_configured=False, youdao_key_hint='')


def _finish(value, state, output):
    """Decode a saved response too, so an OCR crash never needs another upload."""
    from PIL import Image
    from .images import photo_text
    code = str(value.get('errorCode'))
    if code != '0':
        state.update(status='FAILED', error='有道错误码 ' + code)
    else:
        content = base64.b64decode(value['eraseEnhanceImg'], validate=True)
        with Image.open(io.BytesIO(content)) as cleaned:
            if cleaned.width * cleaned.height > 20_000_000:
                raise ValueError('有道返回图片尺寸超限')
            cleaned.load()
            temporary = output.with_suffix('.tmp.png')
            cleaned.save(temporary, format='PNG')
            temporary.replace(output)
            text = photo_text(cleaned.convert('RGB'))
        state.update(status='CLEANED', processed_path=str(output),
                     processed_sha256=sha256(output.read_bytes()).hexdigest(), text=text,
                     request_id=value.get('requestId'), print_preservation_verified=False)
        state.pop('error', None)
    state['finished_at'] = time.time()
    return state


def _upload_bytes(original):
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(original)) as opened:
        if opened.format in ('JPEG', 'PNG', 'BMP') and ((len(original) + 2) // 3) * 4 < 5_000_000:
            opened.load()  # PIL reads the header lazily; reject a truncated photo before billing.
            return original
        image = ImageOps.exif_transpose(opened).convert('RGB')
    image.thumbnail((3000, 3000))
    buffer = io.BytesIO()
    image.save(buffer, format='JPEG', quality=92)
    return buffer.getvalue()


def erase(path, settings, *, cached_only=False):
    if not settings.youdao_erase_enabled:
        return dict(status='DISABLED')
    key, secret = credentials(settings)
    if not key or not secret:
        return dict(status='MISSING_CREDENTIALS', error='请在设置页配置有道去手写应用 ID 和密钥')
    original = Path(path).read_bytes()
    original_hash = sha256(original).hexdigest()
    account = sha256((key + ':' + secret).encode()).hexdigest()
    digest = sha256(('erase-v3:angle1:' + original_hash + ':' + account).encode()).hexdigest()
    directory = settings.data_dir / 'youdao-erase'
    directory.mkdir(parents=True, exist_ok=True)
    marker, output = directory / (digest + '.json'), directory / (digest + '.png')
    response_path = directory / (digest + '.response.json')
    with resource_lock(directory / (digest + '.lock'), timeout=2):
        if marker.is_file():
            old = json.loads(marker.read_text(encoding='utf8'))
            if old.get('status') == 'CLEANED' and output.is_file() and sha256(output.read_bytes()).hexdigest() == old.get('processed_sha256'):
                return dict(old, reused=True)
            if response_path.is_file():
                try:
                    old = _finish(json.loads(response_path.read_text(encoding='utf8')), old, output)
                    _save(marker, old)
                    return dict(old, reused=True)
                except Exception as error:
                    old.update(status='UNKNOWN', error=str(error) or type(error).__name__)
                    _save(marker, old)
            # An interrupted request may have been billed. Do not re-upload it.
            return dict(old, reused=True, error=old.get('error') or '此前请求结果未知或缓存不完整，保留原图继续')
        if cached_only:
            return dict(status='NOT_CACHED')
        q = base64.b64encode(_upload_bytes(original)).decode('ascii')
        if len(q) >= 5_000_000:
            return dict(status='IMAGE_TOO_LARGE', error='图片编码超过有道 5MB 限制')
        salt, current = str(uuid4()), str(int(time.time()))
        signing_input = q if len(q) <= 20 else q[:10] + str(len(q)) + q[-10:]
        sign = sha256((key + signing_input + salt + current + secret).encode()).hexdigest()
        fields = dict(q=q, appKey=key, salt=salt, curtime=current, sign=sign, signType='v3', angle='1')
        state = dict(status='UNKNOWN', original_sha256=original_hash, started_at=time.time(), reused=False)
        _save(marker, state)
        connection = http.client.HTTPSConnection('openapi.youdao.com', timeout=settings.youdao_timeout_seconds)
        try:
            connection.request('POST', '/ocr_writing_erase', body=urlencode(fields).encode('utf8'),
                               headers={'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8'})
            response = connection.getresponse()
            raw_response = response.read(16_000_001)
            if len(raw_response) > 16_000_000 or response.status != 200:
                raise ValueError('有道响应不可用：HTTP ' + str(response.status))
            value = json.loads(raw_response)
            from . import usage
            usage.record(settings, 'youdao', 'erase')        # billed per image actually uploaded
            _save(response_path, value)
            state = _finish(value, state, output)
            _save(marker, state)
            return state
        except Exception as error:
            state['error'] = str(error) or type(error).__name__
            _save(marker, state)
            return state
        finally:
            connection.close()
