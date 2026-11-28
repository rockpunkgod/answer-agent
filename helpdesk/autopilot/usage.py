"""What the paid services were used for: one line per call, summarised for the workbench.

DeepSeek bills tokens and charges far less for the part of a prompt it already
has cached (the identical opening of an earlier request), so its lines keep
cache hits apart from misses. U2 (a weekly points plan) and Youdao (per image)
are counted in calls. Written by the worker, read by the service: a monthly
JSON-lines file in the data folder (usage-YYYY-MM.jsonl).
"""
import hashlib
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path

_lock = threading.Lock()
_question_id = ContextVar('usage_question_id', default=None)


@contextmanager
def question(question_id):
    token = _question_id.set(question_id)
    try:
        yield
    finally:
        _question_id.reset(token)


class QuestionThreadPool(ThreadPoolExecutor):
    """Keep paid work in nested image and verdict workers on the initiating ticket."""
    def submit(self, fn, /, *args, **kwargs):
        return super().submit(copy_context().run, fn, *args, **kwargs)


def _path(settings, moment=None):
    return Path(settings.data_dir) / f'usage-{time.strftime("%Y-%m", time.localtime(moment or time.time()))}.jsonl'


def caller(depth=2):
    """The name of the function that asked for the call ("classify", "answer", "verdict", ...)."""
    try:
        name = sys._getframe(depth).f_code.co_qualname
        return name.split('.<locals>.', 1)[0].rsplit('.', 1)[-1]
    except ValueError:
        return ''


def record(settings, provider, purpose, model='', *, prompt_blocks=None, **numbers):
    line = dict(at=round(time.time(), 1), question_id=_question_id.get(), provider=provider, purpose=purpose, model=model,
                **{k: int(v) for k, v in numbers.items() if isinstance(v, (int, float))})
    if prompt_blocks is not None:
        line['prompt_blocks'] = prompt_blocks
    try:
        with _lock, open(_path(settings), 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + '\n')
    except OSError:
        pass        # counting must never stop an answer


def _prompt_blocks(messages):
    """Compare exact local inputs across real receipts without retaining words or photos."""
    result = []
    for index, msg in enumerate(messages):
        content = msg.get('content')
        if not isinstance(content, (str, list)):
            return None
        parts = [{'type': 'text', 'text': content}] if isinstance(content, str) else content
        for part in parts:
            kind = part.get('type') if isinstance(part, dict) else None
            if kind == 'text':
                value = part.get('text')
            elif kind == 'image_url':
                image = part.get('image_url')
                value = image.get('url') if isinstance(image, dict) else None
            else:
                return None
            if not isinstance(value, str):
                return None
            raw = value.encode('utf-8')
            # Byte offsets are local comparison points, never billed token counts.
            marks = {n: hashlib.sha256(raw[:n]).hexdigest()[:32] for n in (512, 2048, 8192)
                     if kind == 'text' and n < len(raw)}
            marks[len(raw)] = hashlib.sha256(raw).hexdigest()[:32]
            result.append([index, msg.get('role'), kind, len(raw), marks])
    return result


def deepseek(settings, model, value, purpose, messages=None):
    usage = (value or {}).get('usage') or {}
    details = usage.get('completion_tokens_details') or {}
    blocks = _prompt_blocks(messages) if messages and purpose in ('classify', 'answer') else None
    record(settings, 'deepseek', purpose, model, prompt_blocks=blocks, prompt=usage.get('prompt_tokens') or 0,
           hit=usage.get('prompt_cache_hit_tokens') or 0, miss=usage.get('prompt_cache_miss_tokens') or 0,
           output=usage.get('completion_tokens') or 0, reasoning=details.get('reasoning_tokens') or 0)


def lines(settings, since):
    out = []
    months = {time.strftime('%Y-%m', time.localtime(since)), time.strftime('%Y-%m', time.localtime())}
    for month in sorted(months):
        path = Path(settings.data_dir) / f'usage-{month}.jsonl'
        try:
            text = path.read_text(encoding='utf-8')
        except OSError:
            continue
        for raw in text.splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if line.get('at', 0) >= since:
                out.append(line)
    return out


def summary(settings, hours=24):
    """{provider: {purpose: {calls, prompt, hit, miss, output, reasoning}}} over the last `hours`."""
    result = {}
    for line in lines(settings, time.time() - hours * 3600):
        slot = result.setdefault(line.get('provider', ''), {}).setdefault(line.get('purpose') or '其他', {})
        slot['calls'] = slot.get('calls', 0) + 1
        for key in ('prompt', 'hit', 'miss', 'output', 'reasoning'):
            if key in line:
                slot[key] = slot.get(key, 0) + line[key]
    return result


def describe(summary, provider, only=None, besides=(), label=''):
    """One line for the workbench: calls, input with its cached share, output."""
    slots = {k: v for k, v in (summary.get(provider) or {}).items()
             if (only is None or k in only) and k not in besides}
    calls = sum(s.get('calls', 0) for s in slots.values())
    if not calls:
        return ''
    if provider != 'deepseek':
        return f'{label}近 24 小时 {calls} 次'
    prompt = sum(s.get('prompt', 0) for s in slots.values())
    hit = sum(s.get('hit', 0) for s in slots.values())
    output = sum(s.get('output', 0) for s in slots.values())
    share = f'，其中缓存命中 {hit * 100 // prompt}%' if prompt else ''
    return f'{label}近 24 小时 {calls} 次，输入 {prompt // 1000}k token{share}，输出 {output // 1000}k'
