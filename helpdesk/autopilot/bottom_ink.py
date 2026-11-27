"""Read a bottom-clipped correction only when its crossed original and printed owner are visible."""

import re
from functools import lru_cache

import cv2
import numpy as np
from PIL import Image, ImageOps

from .margin_choices import _STEM, _strike_touches_black
from .mark_geometry import _single_choice
from .vision import ocr


def _letter(image):
    reads = ocr(ImageOps.expand(image, border=12, fill='white'), upright=True)
    if len(reads) == 1 and re.fullmatch('[A-Da-d]', reads[0][1].strip()):
        return reads[0][1].strip().upper()
    return ''


def _components(mask):
    # A clipped letter and the crossing stroke can be separate before word joining.
    h, w = mask.shape
    if not mask[-1].any():
        return [], []
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype('uint8'), 8)
    boxes = [
        (int(x), int(y), int(x + ww), int(y + hh))
        for x, y, ww, hh, area in stats[1:]
        if area >= 30 and max(ww, hh) >= 12 and x > 0 and x + ww < w
    ]
    glyphs = [b for b in boxes if b[3] == h]
    return glyphs, [b for b in boxes if b[3] < h]


def _joined_at_edge(mask, strike, glyph):
    x, y = min(strike[0], glyph[0]), min(strike[1], glyph[1])
    r, b = max(strike[2], glyph[2]), max(strike[3], glyph[3])
    joined = cv2.dilate(mask[y:b, x:r].astype('uint8'), np.ones((9, 15), 'uint8'))
    _, labels = cv2.connectedComponents(joined, connectivity=8)

    def component(box):
        a, v, c, d = box
        return set(np.unique(labels[v - y : d - y, a - x : c - x][mask[v:d, a:c]]))

    return bool(component(strike) & component(glyph) & set(np.unique(labels[-1])))


def find(image, mask, colour):
    if colour != '红':
        return None
    glyphs, interior = _components(mask)
    pairs = [
        (s, g)
        for g in glyphs
        for s in interior
        if s[1] < g[1]
        and abs(s[2] - g[0]) <= g[2] - g[0]
        and abs(s[3] - g[1]) <= (g[3] - g[1]) // 2
        and _joined_at_edge(mask, s, g)
        and _strike_touches_black(image, mask, s)
    ]
    if not pairs:
        return None
    from .grading import separate

    readings = ocr(image, upright=True)
    stems = [(m[2], box) for box, text, _ in readings if (m := _STEM.match(text))]
    matches = []
    for strike, glyph in pairs:
        a, v, c, d = glyph
        x, y, r, b = strike
        # A second column, next question or unrelated margin note cannot certify ownership.
        owners = [(n, rect) for n, rect in stems if rect[1] <= (y + b) / 2 <= rect[3] and x < rect[0] < r]
        if len(owners) != 1:
            continue
        n, rect = owners[0]
        if any(other[1] > rect[3] for _, other in stems):
            continue
        choices = [
            (m[1], box)
            for box, text, _ in readings
            if box[1] >= rect[1]
            for m in re.finditer(r'(?:^|\s)([A-D])[.．、]\s*\S', text)
        ]
        if sorted(k for k, _ in choices) != list('ABCD'):
            continue
        first = next(box for k, box in choices if k == 'A')
        if not (
            first[0] - (rect[3] - rect[1]) <= a <= first[0] + (rect[3] - rect[1])
            and first[1] <= v <= first[3] + (first[3] - first[1])
        ):
            continue
        red = _letter(Image.fromarray((~mask[v:d, a:c]).astype('uint8') * 255))
        if not red or _letter(image.crop(glyph)) != red:
            continue
        height, width = b - y, r - x
        region = (max(0, x - width // 12), max(0, y - height // 10), r, min(image.height, b + height // 3))
        x0, y0, x1, y1 = region
        black, _ = separate(image.crop(region), mask[y0:y1, x0:x1])
        original = _single_choice(black)
        if original and original != red:
            matches.append(dict(number=n, student=original, letter=red, boxes=[strike, glyph]))
    return matches[0] if len(matches) == 1 else None


@lru_cache(maxsize=128)
def from_original(path, source_key):
    from .grading import _upright, mark_ink

    image = _upright(path)
    mask, colour = mark_ink(image)
    return find(image, mask, colour)


def apply(result, pair, first_id):
    result['bottom_ink_checked'] = True
    if not pair:
        return
    n = pair['number']
    ids = [first_id, first_id + 1]
    result.update(red_marks=ids[-1], bottom_ink_boxes=pair['boxes'])
    groups = [m for m in result.get('materials', []) if m.get('type') in ('阅读理解', '其他')]
    rows = [r for m in groups for r in m.get('items', []) if r.get('number') == n]
    if len(rows) != 1:
        return
    row = rows[0]
    if row.get('frame_region_ids') or row.get('paired_mark_verified') and set(row.get('ids', [])) - set(ids):
        return
    row.update(
        student=pair['student'],
        correction=pair['letter'],
        mark='错',
        ids=ids,
        evidence=f'印刷第{n}题旁的原选被红线划过，下方另写红笔订正，两处分别从原图与分色图核实。',
        paired_mark_verified=True,
        margin_original_verified=True,
        bottom_pair_verified=True,
    )
    row.pop('original_uncertain', None)
    row.pop('correction_unclear', None)
    for group in groups:
        for other in group.get('items', []):
            claimed = set(other.get('ids') or ())
            if other is not row and claimed and claimed <= set(ids) and not other.get('paired_mark_verified'):
                other.update(
                    mark='看不清', correction='', ids=[], evidence=f'该红笔位于印刷第{n}题，此题批改待核。'
                )


def restore(result, path, key):
    if (
        not result
        or result.get('bottom_ink_checked')
        or not any(m.get('type') in ('阅读理解', '其他') for m in result.get('materials', []))
    ):
        return False
    # Reuse the paid whole-page readings, including records made before this repair.
    try:
        pair = from_original(str(path), key)
    except (OSError, ValueError, RuntimeError, cv2.error):
        warning = '页底笔迹复核暂未完成，保留已有卷面记录。'
        result['mark_warnings'] = list(dict.fromkeys([*(result.get('mark_warnings') or []), warning]))
        return False
    apply(result, pair, (result.get('red_marks') or 0) + 1)
    return True
