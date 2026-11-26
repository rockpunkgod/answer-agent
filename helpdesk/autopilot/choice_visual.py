"""Recover printed blank positions and illustrated choices from the selected original."""

import hashlib
import json
import logging
import re
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import ImageDraw, ImageFont

from .common import question_numbers
from .images import _load, photo_text, upright
from .vision import ocr

log = logging.getLogger('autopilot')
NUMBER = re.compile(r'^\s*(\d{1,3})\s*[.．、)]\s*', re.M)
OPTION = re.compile(r'[（(]\s*([ABCD])\s*[)）]|(?<!\S)([ABCD])[.．、)]\s*')
PICTURE = re.compile(
    r'\b(?:which|what)\b[^?\n]{0,100}\b(?:pictures?|diagrams?|illustrations?|drawings?|graphs?|maps?)\b', re.I
)


def _question_blocks(words):
    numbers = list(NUMBER.finditer(words))
    result = {}
    for i, num in enumerate(numbers):
        block = words[num.end() : numbers[i + 1].start() if i + 1 < len(numbers) else None]
        option = OPTION.search(block)
        if option:
            n = int(num[1])
            result[n] = block if n not in result else ''
    return result


def _stems(words):
    return {
        n: ' '.join(OPTION.split(block, maxsplit=1)[0].split())
        for n, block in _question_blocks(words).items()
        if block
    }


def _text_key(words):
    return re.sub(r'[^a-z0-9]', '', words.lower())


@lru_cache(maxsize=24)
def _marked_stems(path, size, modified):
    with _load(path) as source:
        page = upright(source).convert('RGB')
    page.thumbnail((2200, 2200))
    pixels = np.asarray(page.convert('L'))
    w, h = page.size
    ink = (pixels < 150).astype('uint8')
    lines = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, max(14, w // 50)), np.uint8))
    _, _, boxes, _ = cv2.connectedComponentsWithStats(lines)
    draw = ImageDraw.Draw(page)
    found = False
    for x, y, width, height, _ in boxes[1:]:
        if not (w * 0.018 <= width <= w * 0.16 and height <= max(3, h // 400)):
            continue
        font = ImageFont.load_default(size=max(12, min(w // 58, int(width * 0.38))))
        length = int(draw.textlength('GAP', font=font))
        top = int(y - font.size)
        # A label must fit in the actual empty space above the printed rule.
        if length + 2 > width or top < 0 or ink[top : y - 2, x + 2 : x + width - 2].mean() > 0.035:
            continue
        draw.rectangle((int(x), top, int(x + width - 1), int(y + height)), fill='white')
        draw.text((int(x + (width - length) // 2), int(y)), 'GAP', font=font, fill='black', anchor='ls')
        found = True
    return _stems(photo_text(page)) if found else {}


def _blank_rows(photo, requested):
    original = _stems(photo.get('text') or '')
    wanted = {
        n
        for n in requested & original.keys()
        if original[n] and '?' not in original[n] and not re.search(r'_{2,}|\bGAP\b', original[n], re.I)
    }
    if not wanted:
        return []
    path = Path(photo['image_path'])
    stat = path.stat()
    marked = _marked_stems(str(path), stat.st_size, stat.st_mtime_ns)
    result = []
    for n in sorted(wanted):
        stem = marked.get(n, '')
        if stem.count('GAP') == 1 and _text_key(stem.replace('GAP', '')) == _text_key(original[n]):
            result.append(f'图{photo["image_number"]}第{n}题 {stem.replace("GAP", " ____ ").strip()}')
    return result


def _quadrants(page, number):
    rows = ocr(page, upright=True, tight_lines=True)
    starts = [box for box, s, _ in rows if (m := NUMBER.match(s)) and int(m[1]) == number]
    if len(starts) != 1:
        return []
    stem = starts[0]
    bottom = min((box[1] for box, s, _ in rows if box[1] > stem[3] and NUMBER.match(s)), default=page.height)
    groups = {}
    for box, s, _ in rows:
        m = re.fullmatch(r'\s*([（(]?)([ABCD])([)）.．])\s*', s)
        if m and stem[3] <= box[1] < bottom:
            labels = groups.setdefault((bool(m[1]), m[3] in '.．'), {})
            labels.setdefault(m[2], []).append(box)
    grids = [
        {k: v[0] for k, v in labels.items()}
        for labels in groups.values()
        if set(labels) == set('ABCD') and all(len(v) == 1 for v in labels.values())
    ]
    if len(grids) != 1:
        return []
    labels = grids[0]
    a, b, c, d = (labels[k] for k in 'ABCD')
    height = max(q[3] - q[1] for q in (a, b, c, d))
    if (
        max(abs(a[1] - b[1]), abs(c[1] - d[1]), abs(a[0] - c[0]), abs(b[0] - d[0])) > height
        or min(b[0] - a[0], c[1] - a[1]) < 3 * height
    ):
        return []
    split_x = min(b[0], d[0]) - height // 4
    split_y = min(c[1], d[1]) - height // 4
    right = min(page.width, split_x + b[0] - a[0])
    lower = min(bottom, split_y + c[1] - a[1])
    return [
        page.crop(
            (
                max(0, q[0] - height // 4),
                max(0, q[1] - height // 4),
                split_x if k in 'AC' else right,
                split_y if k in 'AB' else lower,
            )
        )
        for k, q in zip('ABCD', (a, b, c, d))
    ]


def _figures(photo, n, settings):
    from .checked_papers import fingerprint
    from .locking import resource_lock

    digest = fingerprint(photo)
    if not digest:
        return None
    key = hashlib.sha256(f'grid-v1:{digest}:{n}:{settings.u2_model}'.encode()).hexdigest()
    cached = settings.data_dir / 'u2-grade' / ('figure-' + key + '.json')
    with resource_lock(cached.with_suffix('.lock'), timeout=3):
        return _read_figures(photo, n, settings, cached, digest)


def _read_figures(photo, n, settings, cached, digest):
    from . import grading

    try:
        prior = json.loads(cached.read_bytes())
        if (
            prior.get('sha256') == digest
            and prior.get('number') == n
            and set(prior.get('options', {})) == set('ABCD')
        ):
            return prior['options']
    except (FileNotFoundError, ValueError):
        pass
    if not settings.u2_enabled or not grading.credentials(settings):
        return None
    with _load(photo['image_path']) as src:
        page = upright(src).convert('RGB')
    page.thumbnail((2200, 2200))
    tiles = _quadrants(page, n)
    if not tiles:
        return None
    content = [
        dict(
            type='text',
            text='请只描述四张选择题插图中看得见的主体、数量、形状、方位和印着的字。每张一句中文；不能辨清的写看不清。不要做题或猜测作用。只返回 JSON，键 A、B、C、D，值为各图描述。',
        )
    ]
    for letter, tile in zip('ABCD', tiles):
        content.extend(
            [
                dict(type='text', text=f'原卷选项 {letter}'),
                dict(type='image_url', image_url={'url': grading._url(tile)}),
            ]
        )
    value = grading._json(
        grading.chat(
            settings,
            [dict(role='user', content=content)],
            attempts=1,
            timeout=min(30, settings.u2_timeout_seconds),
        )
    )
    if (
        isinstance(value, dict)
        and set(value) == set('ABCD')
        and all(isinstance(v, str) and 0 < len(v.strip()) <= 300 for v in value.values())
    ):
        grading._save_cache(cached, dict(sha256=digest, number=n, options=value))
        return value
    return None


def notes(payload, task, settings, warn):
    kind = task.get('type')
    if kind not in ('阅读理解', '其他英语问题'):
        return ''
    wanted = question_numbers(task.get('targets') or '')
    pages = set(task.get('images') or [])
    notes = []
    for photo in payload.get('image_catalog') or []:
        words = photo.get('text') or ''
        if photo.get('image_number') not in pages or not photo.get('image_path') or not wanted:
            continue
        if kind == '其他英语问题' and re.search(r'[（(]A[)）]', words):
            try:
                notes.extend(_blank_rows(photo, wanted))
            except Exception as exc:
                warn(f'图{photo["image_number"]}的印刷空位补读未完成（{type(exc).__name__}），沿用原题文字。')
        elif kind == '阅读理解' and PICTURE.search(words):
            for n, block in _question_blocks(words).items():
                bank = OPTION.search(block)
                if n not in wanted or not bank or not PICTURE.search(block[: bank.start()]):
                    continue
                # A question about a picture can still have four complete textual answers.
                labels = list(OPTION.finditer(block))
                if not any(not block[a.end() : b.start()].strip() for a, b in zip(labels, labels[1:])):
                    continue
                title = f'图{photo["image_number"]}第{n}题'
                try:
                    opts = _figures(photo, n, settings)
                except Exception as exc:
                    log.warning('Figure read failed: %s', type(exc).__name__)
                    opts = None
                if opts:
                    notes.append(
                        title + '（原图分格，U2 读图）：' + ' | '.join(f'{k}. {opts[k]}' for k in 'ABCD')
                    )
                else:
                    warn(title + '的配图选项未能辨清，已在送模材料中注明。')
                    notes.append(title + '为配图题，四幅选项图像尚未辨清。')
    return '\n'.join(notes)
