"""Resolve a split black answer and red correction against the photographed question block."""

import re
from collections import Counter

import cv2
import numpy as np
from PIL import Image, ImageOps

from .mark_geometry import _single_choice
from .vision import ocr


_STEM = re.compile(
    r'^\s*(?:[(（)）]\s*)?(?:([A-D])[.．]?\s*)?(\d{1,2})\s*[.．、]\s*(?:what|how|why|which|who|where|when|according)\b',
    re.I,
)
_OPTION = re.compile(r'^\s*([A-D])[.．、]\s*\S')


def _strike_touches_black(image, mask, box):
    x, y, r, b = box
    ink = mask[y:b, x:r]
    ys, xs = np.nonzero(ink)
    if not len(xs) or not np.ptp(xs) or not np.ptp(ys) or np.corrcoef(xs, ys)[0, 1] <= 0.90:
        return False
    gray = np.asarray(image.crop(box).convert('L'))
    dark = (gray < np.median(gray) - 45) & ~ink
    near = cv2.dilate(dark.astype('uint8'), np.ones((7, 7), np.uint8))
    h, w = ink.shape
    return np.count_nonzero((near & ink)[h // 5 : 4 * h // 5, w // 5 : 4 * w // 5]) >= 10


def _black_under_strike(image, mask, box, student):
    from .grading import separate
    if not _strike_touches_black(image, mask, box):
        return False
    x, y, r, b = box
    h, w = b-y, r-x
    v, d = max(0, y - h // 12), min(image.height, b + round(h / 16))
    for pad in (0, w // 8):
        a, c = max(0, x - pad), min(image.width, r + pad)
        black, _ = separate(image.crop((a, v, c, d)), mask[v:d, a:c])
        symbols = ocr(ImageOps.expand(black, border=12, fill='white'), upright=True)
        if len(symbols) == 1 and symbols[0][1].strip() == student:
            return True
    return False


def _margin_pair(image, mask, boxes, stem, below, readings, row):
    x, y, _, b = stem
    options = [(m[1], rect) for rect, t, _ in readings if (m := _OPTION.match(t)) and b <= rect[1] < below]
    if sorted(k for k, _ in options) != list('ABCD') or row.get('student') not in ('A', 'B', 'C', 'D'):
        return
    left = min(rect[0] for _, rect in options)
    foot = max(rect[3] for _, rect in options)
    h = max(rect[3] - rect[1] for _, rect in options)
    near = [
        (k, rect)
        for k, rect in enumerate(boxes, 1)
        if left - 4 * h <= rect[0] < x
        and rect[2] <= left
        and y <= rect[1] < min(below, foot + h)
        and rect[3] < below
        and rect[3] - rect[1] >= h // 2
    ]
    pairs = []
    for k, strike in near:
        for j, (a, v, c, d) in near:
            if k == j or not (strike[3] - h // 3 <= v <= strike[3] + h and v <= foot + h and d > foot):
                continue
            if min(strike[2], c) <= max(strike[0], a):
                continue
            letter = _single_choice(Image.fromarray((~mask[v:d, a:c]).astype('uint8') * 255))
            if letter and letter != row['student'] and _black_under_strike(image, mask, strike, row['student']):
                pairs.append(([k, j], letter))
    return pairs[0] if len(pairs) == 1 else None


def reconcile(result, image, mask, boxes, rows, readings):
    stems = [(m[2], (m[1] or '').upper(), rect) for rect, t, _ in readings if (m := _STEM.match(t))]
    counts = Counter(n for n, _, _ in stems)
    row_counts = Counter(r['number'] for r in rows)
    student_views = (result.get('looks') or [])[:2]
    observed = {
        r.get('number') for look in student_views for m in look.get('materials', []) for r in m.get('items', [])
    }
    warnings = []
    consumed = set()
    for n, prefix, rect in stems:
        if counts[n] != 1 or row_counts[n] != 1:
            continue
        row = next(r for r in rows if r['number'] == n)
        if row.get('paired_mark_verified') or row.get('frame_region_ids') or row.get('original_uncertain'):
            continue
        if (
            prefix
            and not row.get('ids')
            and not row.get('correction')
            and row.get('student') != prefix
            and row.get('mark') in ('看不清', '未批改', '未作答')
        ):
            # Read the prefix and the actual printed question together again on the original crop.
            x, y, _, b = rect
            h = b - y
            local_letters = set()
            for width, top, bottom in ((5 * h, h // 3, h // 4), (6 * h, h // 2, h // 2)):
                area = (
                    max(0, x - h // 2),
                    max(0, y - top),
                    min(image.width, x + width),
                    min(image.height, b + bottom),
                )
                local = ocr(ImageOps.expand(image.crop(area), border=12, fill='white'), upright=True)
                local_letters.update(
                    m[1].upper() for _, t, _ in local if (m := _STEM.match(t)) and m[1] and m[2] == n
                )
            if local_letters == {prefix}:
                row['student'] = prefix
                warnings.append(f'印刷第{n}题前的原选字母经行特写复读为 {prefix}。')
        below = min((r[1] for _, _, r in stems if r[1] > rect[3]), default=image.height)
        if len(boxes) < 2 or n not in observed:
            continue
        pair = _margin_pair(image, mask, boxes, rect, below, readings, row)
        if not pair:
            continue
        ids, letter = pair
        if row.get('correction') not in (None, '', letter) or set(row.get('ids') or []) - set(ids):
            continue
        owners = [r for r in rows if r is not row and set(ids).intersection(r.get('ids') or [])]
        if any(
            r['number'] in observed
            or r['number'] in counts
            or r.get('student') not in ('', '?', None)
            or set(r['ids']) - set(ids)
            for r in owners
        ):
            continue
        row.update(
            mark='错',
            correction=letter,
            ids=ids,
            paired_mark_verified=True,
            margin_original_verified=True,
            evidence=f'第{n}题四个印刷选项旁，划线下的原选和另写的红笔 {letter} 已分色核对。',
        )
        consumed.update(id(r) for r in owners)
        warnings.append(f'第{n}题选项旁的红笔 {letter} 已归回本题。')
    for row in rows:
        n = row['number']
        if n in counts or row.get('student') or row.get('ids') or row.get('mark') != '未作答':
            continue
        if stems and any(
            re.search(rf'第\s*{re.escape(n)}\s*题(?:没有|未见|看不到)题干和选项', look.get('note') or '')
            for look in student_views
        ):
            consumed.add(id(row))
            warnings.append(f'看图提及第{n}题，但原记录明确未见题干和选项，已保留为未定位的题号线索。')
    if consumed:
        uncertain = result.setdefault('unlocated_grade_rows', [])
        for m in result['materials']:
            uncertain.extend(r.copy() for r in m.get('items', []) if id(r) in consumed)
            m['items'] = [r for r in m.get('items', []) if id(r) not in consumed]
    return warnings
