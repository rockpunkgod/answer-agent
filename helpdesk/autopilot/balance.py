"""Read-only balance snapshots. U Plan sends quota fields from its signed-in browser.

DeepSeek: https://api-docs.deepseek.com/api/get-user-balance/
Youdao public API index: https://ai.youdao.com/doc.s
No public account-balance API was found in the Youdao documentation; the
console link is explicit instead of presenting an estimate as a live balance.
"""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from hmac import compare_digest
import http.client
import json
import threading
import time
from urllib.parse import urlsplit

from .grading import credentials as u2_credentials
from .youdao import credential_status

TTL_SECONDS = 300
_cache = {}
_lock = threading.Lock()
U2_SYNC_PATH = '/api/balances/u2-sync'
U2_SYNC_ORIGIN = 'chrome-extension://pdledbgpfgicbmalcllociodicocedpd'
_u2_lock = threading.Lock()
_u2_live = None


def _now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def _money(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError('Invalid amount')
    return format(number, 'f')


def _deepseek(settings, key):
    result = dict(status='UNAVAILABLE', message='余额暂时无法查询', items=[],
                  updated_at=_now(), console_url='https://platform.deepseek.com/')
    if not key:
        return dict(result, status='MISSING_CREDENTIALS', message='请先配置 DeepSeek API 密钥')
    base = urlsplit(settings.deepseek_base_url)
    if (base.scheme != 'https' or base.netloc not in ('api.deepseek.com', 'api.deepseek.com:443')
            or base.path.rstrip('/') not in ('', '/v1') or base.query or base.fragment):
        return dict(result, status='UNSUPPORTED', message='当前使用自定义模型服务地址，请到对应服务商查看余额')
    connection = http.client.HTTPSConnection('api.deepseek.com', timeout=12)
    try:
        connection.request('GET', '/user/balance', headers={
            'Authorization': 'Bearer ' + key, 'Accept': 'application/json'})
        response = connection.getresponse()
        raw = response.read(100_001)
        if response.status in (401, 403):
            return dict(result, status='AUTH_ERROR', message='DeepSeek 密钥无效或无查询权限')
        if response.status != 200:
            return dict(result, message=f'DeepSeek 余额查询失败（HTTP {response.status}）')
        if len(raw) > 100_000:
            raise ValueError('Response too large')
        value = json.loads(raw)
        rows = value.get('balance_infos')
        if not isinstance(rows, list) or not isinstance(value.get('is_available'), bool):
            raise ValueError('Unexpected response')
        items = [dict(currency=str(row['currency']), total=_money(row['total_balance']),
                      granted=_money(row['granted_balance']), topped_up=_money(row['topped_up_balance']))
                 for row in rows]
        return dict(result, status='OK', items=items, is_available=value['is_available'],
                    message='余额已更新' if value['is_available'] else '账户当前余额不足以调用 API')
    except (OSError, http.client.HTTPException):
        return dict(result, message='DeepSeek 余额查询连接失败，请稍后刷新')
    except (ValueError, TypeError, KeyError, AttributeError, InvalidOperation):
        return dict(result, message='DeepSeek 余额返回格式无法识别')
    finally:
        connection.close()


def snapshot(settings, refresh=False):
    """Return UI-safe provider data; cache by account for five minutes in memory."""
    key = settings.deepseek_key()
    youdao = credential_status(settings)
    u2_key = u2_credentials(settings)
    identity = sha256((str(settings.data_dir) + '\0' + settings.deepseek_base_url + '\0' + key
                       + '\0' + str(youdao['youdao_configured'])).encode()).hexdigest()
    with _lock:
        previous = _cache.get(identity)
        if not refresh and previous and time.monotonic() - previous[0] < TTL_SECONDS:
            return dict(deepcopy(previous[1]), u2=_u2(settings, u2_key))
        value = dict(deepseek=_deepseek(settings, key), youdao=dict(
            status='CONSOLE_REQUIRED',
            message='未找到有道官方公开的余额查询接口，请到控制台查看', items=[],
            updated_at=None, configured=youdao['youdao_configured'],
            console_url='https://ai.youdao.com/console/#/'))
        # Only retain the current account's snapshot after settings/key changes.
        _cache.clear()
        _cache[identity] = (time.monotonic(), value)
        return dict(deepcopy(value), u2=_u2(settings, u2_key))


def receive_u2_quota(settings, data):
    global _u2_live
    key = u2_credentials(settings)
    digest = sha256(key.encode()).hexdigest()
    fingerprint = data.get('account')
    if not key.startswith('tp-') or not isinstance(fingerprint, str) or not compare_digest(digest.encode(), fingerprint.encode()):
        raise ValueError('云知声登录账号与工作台配置的 U Plan 密钥不一致')
    try:
        amounts = [Decimal(str(data[field])) for field in ('weekly_remaining', 'weekly_total')]
        if not all(v.is_finite() and v.adjusted() >= -12 for v in amounts) or not 0 <= amounts[0] <= amounts[1] <= 10**12:
            raise ValueError('无效的 U Plan 积分')
    except (KeyError, TypeError, InvalidOperation) as error:
        raise ValueError('无效的 U Plan 积分') from error
    item = dict(currency='积分', total=_money(amounts[0]), limit=_money(amounts[1]))
    with _u2_lock:
        _u2_live = digest, time.monotonic(), _now(), item


def _u2(settings, key):
    result = dict(status='CONSOLE_REQUIRED', items=[], updated_at=None, configured=bool(key))
    if not key:
        return dict(result, status='MISSING_CREDENTIALS', message='请先配置 U2 Flash API 密钥')
    try:
        base = urlsplit(settings.u2_base_url)
        official = base.scheme == 'https' and base.netloc in ('maas-api.unisound.com', 'maas-api.unisound.com:443')
    except ValueError:
        official = False
    if not official:
        return dict(result, status='UNSUPPORTED', message='请到当前模型服务商查看余额或剩余额度')
    if key.startswith('tp-'):
        result.update(message='等待已登录的云知声浏览器同步 U Plan 积分',
                      console_url='https://maas.unisound.com/admin/subscript')
        with _u2_lock:
            live = _u2_live
        if live and live[0] == sha256(key.encode()).hexdigest():
            stale = time.monotonic() - live[1] > 180
            result.update(status='STALE' if stale else 'OK', updated_at=live[2], items=[dict(live[3])],
                          message='上次同步的每周剩余积分' if stale else 'U Plan 每周剩余积分')
        return result
    return dict(result, message='账户余额和资源包用量请在云知声控制台查看',
                console_url='https://maas.unisound.com/admin/plan/balance?model=u2-flash')
