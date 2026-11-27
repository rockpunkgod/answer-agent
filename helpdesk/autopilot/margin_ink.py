"""Read faint red letters beside printed choices, and distinguish a circled number from a verdict."""

import re
import json
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .mark_geometry import _locations, _shape
from .vision import ocr


def _rows(result):
    return [
        row
        for m in result.get('materials', [])
        if m.get('type') in ('阅读理解', '其他')
        for row in m.get('items', [])
        if str(row.get('number', '')).isdigit()
    ]


def _colour_claims(result, number):
    # The plain (pencil/black) channel can itself attribute its verdict to coloured ink.
    for look in (result.get('looks') or [])[2:]:
        for sentence in re.split('[。；;\n]', look.get('note') or ''):
            nums = re.findall(r'(?:第\s*(\d+)\s*题|题\s*(\d+))', sentence)
            if (
                len(nums) == 1
                and number in nums[0]
                and not re.search(r'黑笔|铅笔|没有|未见|未发现|[无非]红', sentence)
                and re.search(r'红[色笔]?.{0,5}[勾钩叉√×]', sentence)
            ):
                yield sentence


def _circled(mask, readings, numbers):
    contours, tree = cv2.findContours(mask.astype(np.uint8), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if tree is None:
        return set()
    holes = [c for c, node in zip(contours, tree[0]) if node[3] >= 0]
    found = set()
    for (x, y, right, bottom), text, _ in readings:
        number = re.fullmatch(r'\s*(\d{1,2})[.．、)]?\s*', text)
        if not number or number[1] not in numbers:
            continue
        centre = ((x + right) / 2, (y + bottom) / 2)
        for hole in holes:
            if cv2.pointPolygonTest(hole, centre, False) <= 0:
                continue
            others = [
                ((a + c) / 2, (b + d) / 2)
                for (a, b, c, d), _, _ in readings
                if (a, b, c, d) != (x, y, right, bottom)
            ]
            if not any(cv2.pointPolygonTest(hole, p, False) >= 0 for p in others):
                found.add(number[1])
                break
    return found


def _views(image, box):
    x, y, right, bottom = box
    w, h = right - x, bottom - y
    crop = image.crop(
        (
            max(0, x - w // 2),
            max(0, y - h // 3),
            min(image.width, right + w // 2),
            min(image.height, bottom + h // 3),
        )
    )
    rgb = np.asarray(crop).astype(np.float32)
    paper = np.median(rgb.reshape(-1, 3), axis=0)
    norm = rgb / np.maximum(paper, 1)
    red = np.maximum(0, norm[:, :, 0] - np.maximum(norm[:, :, 1], norm[:, :, 2]))
    # Estimate paper tint outside the glyph and stretch contrast locally, preserving faint ends.
    low = np.percentile(red[:, : max(1, w // 5)], 95)
    high = np.percentile(red, 99.5)
    strength = np.clip((red - low) / max(0.01, high - low), 0, 1)
    base = (185 + np.asarray(crop.convert('L'), dtype=float) / 255 * 70) * (1 - strength)
    colour = np.stack([base + v * strength for v in (185, 15, 33)], axis=2)
    return crop, Image.fromarray(colour.astype(np.uint8)), Image.fromarray(((1 - strength) * 255).astype(np.uint8))


def _faint_boxes(image, mask, boxes, ids):
    for mark_id in sorted(i for i in ids if isinstance(i, int) and 1 <= i <= len(boxes)):
        box = boxes[mark_id - 1]
        x, y, right, bottom = box
        if _shape(mask, box)[0] or bottom - y <= right - x:
            continue
        rgb = np.asarray(image.crop(box)).astype(np.int16)
        contrast = rgb[:, :, 0] - np.maximum(rgb[:, :, 1], rgb[:, :, 2])
        # Use the existing strong-red core level. Faint strokes need a closer look at their ends.
        ink = contrast[mask[y:bottom, x:right]]
        if ink.size and np.median(ink) <= 30:
            yield mark_id, box


def _margin_regions(image, mask, boxes, ids, numbers, readings=None):
    candidates = list(_faint_boxes(image, mask, boxes, ids))
    if not candidates:
        return []
    if readings is None:
        readings = ocr(image, upright=True)
    starts = [b for b, t, _ in readings if re.match(r'^\s*A[.．、]\s*\S', t)]
    anchors = _locations(readings, image.width, set(numbers))
    out = []
    for k, box in candidates:
        x, y, right, bottom = box
        nearby = []
        for a, b, c, d in starts:
            h = d - b
            if a - 2 * h <= (x + right) / 2 <= a and b - h / 2 <= (y + bottom) / 2 < b + 2 * h and bottom - y >= h:
                nearby.append((a, b, c, d))
        if len(nearby) != 1:
            continue
        a, b, c, d = nearby[0]
        h = d - b
        left = max(0, min(x - h, a - 2 * h))
        top = max(0, b - 3 * h)
        region = (left, top, min(image.width, max(c, a + 8 * h)), b + h // 2)
        local = {
            n: rect for n, rect in anchors.items() if left <= rect[0] <= a and top <= rect[1] < b and rect[3] <= d
        }
        if not local:
            # Whole-page OCR sometimes loses the stem where handwriting crosses the printed number.
            nearby_text = ocr(image.crop(region), upright=True)
            local = {
                n: (x0 + left, y0 + top, x1 + left, y1 + top)
                for n, (x0, y0, x1, y1) in _locations(nearby_text, region[2] - left, set(numbers)).items()
            }
        if len(local) == 1:
            (n,) = local
            sx, sy, ex, ey = local[n]
            stem_ids = [
                i
                for i, (x0, y0, x1, y1) in enumerate(boxes, 1)
                if sx - (ey - sy) <= (x0 + x1) / 2 <= ex and sy <= (y0 + y1) / 2 <= ey
            ]
            context = (left, max(0, sy - h // 2), region[2], min(image.height, max(d, bottom + h)))
            out.append((n, k, box, stem_ids, context))
    return out


_PROMPT = (
    '这是一名学生真实英语选择题的手写批改特写。只辨认中央那整个较大的红笔或深色字形，不读背景印刷文字。'
    '先描述笔画和开口方向，然后判断它最像哪个选项字母（A、B、C、D），或是勾、叉、斜线，不能辨认填问号。'
    '注意某些学生写字母时笔画没有完全接拢。输出 JSON {"shape":"一句话","symbol":"一个字母或勾或叉或?",'
    '"alternative":"次可能的字形"}'
)


def _open_arc(mask, box):
    """An arm curving left from the top and returning right below differs from the two arms of a tick."""
    x, y, right, bottom = box
    ys, xs = np.nonzero(mask[y:bottom, x:right])
    if len(ys) == 0:
        return None
    bands = np.array_split(np.arange(ys.min(), ys.max() + 1), 8)

    def edges(band):
        pts = xs[(ys >= band[0]) & (ys <= band[-1])]
        return np.percentile(pts, [10, 50, 90]) if pts.size else None

    slices = [edges(b) for b in bands] if all(len(b) for b in bands) else []
    if not slices or any(s is None for s in slices):
        return None
    upper, middle = slices[0], slices[3]
    stroke = np.median([s[2] - s[0] for s in slices[1:4]])
    if not (upper[0] > middle[2] and all(a[1] > b[1] for a, b in zip(slices[:3], slices[1:4]))):
        return None
    # The lower returning arm and the descending left arm must be separate on actual scan lines.
    arms = []
    for row in bands[4].tolist() + bands[5].tolist() + bands[6].tolist():
        px = np.unique(xs[ys == row])
        if len(px) > 1 and max(np.diff(px)) > stroke:
            arms.append((px[-1], row))
    if not arms:
        return None
    tip_x, tip_y = max(arms)
    if tip_x <= upper[2] or min(s[0] for s in slices[4:7]) >= middle[0]:
        return None
    return float(np.degrees(np.arctan2(tip_x - upper[1], tip_y - np.mean(bands[0]))))


def _single_bowl(mask, box):
    """A continuous vertical space inside the upper and lower halves rules out B's middle bar."""
    x, y, right, bottom = box
    tile = mask[y:bottom, x:right]
    rows = np.flatnonzero(tile.any(axis=1))
    if len(rows) < 8:
        return False
    bands = np.array_split(np.arange(rows[0], rows[-1] + 1), 8)
    gaps = []
    for row in np.concatenate(bands[2:6]):
        ink = np.flatnonzero(tile[row])
        if len(ink) < 2:
            return False
        split = np.diff(ink).argmax()
        left, edge = ink[split], ink[split + 1]
        if edge - left <= max(left - ink[0], ink[-1] - edge, 1):
            return False
        gaps.append((left, edge))
    left = max(a for a, _ in gaps) + 1
    right = min(b for _, b in gaps)
    if left >= right or not tile[bands[0], (left + right) // 2].any():
        return False
    # The right branch continues down towards the foot of the left stem.
    # A P would have a lone stem below its small upper bowl.
    lower = [np.flatnonzero(tile[row]) for row in bands[-1]]
    return any(
        len(px) > 1
        and px[0] < left
        and px[-1] < (right + tile.shape[1]) // 2
        and max(np.diff(px)) > 1
        and px[-1] > (left + right) // 2
        for px in lower
    )


def read_region(image, mask, region, ask):
    from .grading import _json, _url

    number, mark_id, box, _, context = region
    seen = []
    original, colour, isolated = _views(image, box)
    angle = _open_arc(mask, box)
    physical = 'C' if angle is not None else 'D' if _single_bowl(mask, box) else ''

    def read(view, prompt=_PROMPT, size=450):
        data = _json(ask(prompt, _url(view, max(1, size / max(view.size)))))
        seen.append(str(data.get('symbol') or '?').strip().upper())

    read(original)
    read(colour)
    if seen[0] != seen[1] or (physical and seen[0] != physical):
        # Deskew an open arc so that its two tips are aligned vertically.
        view = (
            isolated
            if angle is None
            else colour.rotate(-angle, Image.Resampling.BICUBIC, expand=True, fillcolor='white')
        )
        read(view)
    if physical and seen.count(physical) < 2:
        # The wider photograph locates the student's black writing. The adjacent enlargement
        # identifies the particular red stroke under review without supplying any candidate answer.
        row_view = image.crop(context)
        enlarged = colour.resize((colour.width * 2, colour.height * 2))
        panel = Image.new(
            'RGB', (row_view.width + enlarged.width + 12, max(row_view.height, enlarged.height)), 'white'
        )
        panel.paste(row_view, (0, 0))
        panel.paste(enlarged, (row_view.width + 12, 0))
        prompt = (
            '左边是印刷题号和手写原貌，右边放大了同一题另写的浅红色字形。区分黑笔原选与红笔，只判断右图中央的红笔。'
            + _PROMPT
        )
        read(panel, prompt, 900)
    letters = {v for v in seen if v in ('A', 'B', 'C', 'D')}
    letter = next(iter(letters)) if len(letters) == 1 else ''
    if physical:
        opposing = max((seen.count(v) for v in letters if v != physical), default=0)
        # An independent letter read and the physical shape must corroborate each other.
        # Repeated competing letter readings leave this correction unresolved.
        letter = physical if seen.count(physical) and (opposing < 2 or seen.count(physical) > opposing) else ''
    supported = bool(letter) and (seen.count(letter) >= 2 or letter == physical)
    return dict(
        number=str(number),
        id=mark_id,
        views=seen,
        open_arc=angle is not None,
        single_bowl=physical == 'D',
        letter=letter if supported else '',
    )


def _apply(rows, regions, observations):
    warnings = []
    for n, mark_id, _, stem_ids, _ in regions:
        receipt = observations.get(str(mark_id), {})
        if receipt.get('number') != str(n):
            continue
        matches = [row for row in rows if row['number'] == str(n)]
        if len(matches) != 1 or sum(region[0] == n for region in regions) != 1:
            continue
        (target,) = matches
        if target.get('paired_mark_verified') or target.get('frame_region_ids'):
            continue
        ids = {mark_id, *stem_ids}
        if set(target.get('ids') or []) - ids:
            continue
        letter = receipt['letter']
        if letter:
            if target.get('correction') not in (None, '', letter):
                continue
            mark = '看不清' if target.get('student') == letter else '错'
            target.update(
                mark=mark,
                correction=letter,
                ids=[mark_id],
                margin_letter_verified=True,
                evidence=f'印刷第{n}题选项旁的浅红字母，经局部原图与分色复读为 {letter}。',
            )
            target.pop('correction_unclear', None)
            for row in rows:
                source = set(row.get('ids') or [])
                if (
                    row is not target
                    and source
                    and source <= ids
                    and not row.get('paired_mark_verified')
                    and not row.get('margin_letter_verified')
                    and not row.get('correction')
                ):
                    row.update(mark='看不清', ids=[], evidence=f'原判所用色笔落在印刷第{n}题，当前题对错待核。')
        elif (
            receipt.get('open_arc')
            or receipt.get('single_bowl')
            or any(v in ('A', 'B', 'C', 'D') for v in receipt['views'])
        ) and not target.get('correction'):
            target.update(
                mark='看不清', correction_unclear=True, evidence=f'第{n}题的浅红笔迹在不同视角下读法有分歧。'
            )
            warnings.append(target['evidence'])
    return warnings


def _observe(image, mask, regions, key, settings, allow_model, deadline):
    from . import grading as grade
    from .usage import QuestionThreadPool

    receipt = Path(settings.data_dir) / 'u2-margin' / (key + '.json')
    with grade._cache_locks_guard:
        lock = grade._cache_locks.setdefault(receipt, grade.Lock())
    deadline = min(deadline if deadline is not None else float('inf'), time.time() + settings.u2_timeout_seconds)

    def ask(prompt, url):
        for attempt in range(2):
            remaining = deadline - time.time()
            if remaining <= 0:
                raise grade.RetryableGradeError('U2_RETRY_WINDOW_EXPIRED')
            try:
                return grade._ask_grade(settings, prompt, url, effort='high', attempts=1, timeout=remaining)
            except grade.RetryableGradeError:
                if attempt:
                    raise

    def read(region):
        try:
            return read_region(image, mask, region, ask)
        except (grade.GradeError, ValueError, OSError):
            return None

    with lock:
        try:
            saved = json.loads(receipt.read_text(encoding='utf8'))
        except (OSError, ValueError):
            saved = {}
        missing = [v for v in regions if saved.get(str(v[1]), {}).get('number') != str(v[0])]
        if allow_model and missing:
            with QuestionThreadPool(max_workers=3, thread_name_prefix='u2-ink') as pool:
                for item in pool.map(read, missing):
                    if item:
                        saved[str(item['id'])] = item
            if saved:
                grade._save_cache(receipt, saved)
    return saved


def review(result, path, key, settings, *, allow_model, deadline=None):
    from . import grading as grade

    rows = _rows(result)
    if result.get('margin_ink_checked') == grade.MARGIN_INK_VERSION or not rows:
        return result
    suspects = [
        r
        for r in rows
        if r.get('ids')
        and not r.get('paired_mark_verified')
        and not r.get('correction')
        and not r.get('frame_region_ids')
    ]
    plain = {
        r['number']: list(_colour_claims(result, r['number']))
        for r in rows
        if not result.get('red_marks') and r.get('mark') in ('错', '对') and not r.get('ids')
    }
    plain = {n: claims for n, claims in plain.items() if claims}
    grid = any(row.get('ids') and not row.get('paired_mark_verified') and not row.get('frame_region_ids')
               for row in rows) and (len(rows) > 1 or any(row.get('mark') == '错' for row in rows))
    if not suspects and not plain and not grid:
        return result
    warnings = []
    image = grade._upright(path)
    mask, colour = grade.mark_ink(image)
    if colour != '红':
        result['margin_ink_checked'] = grade.MARGIN_INK_VERSION
        return result
    if plain:
        circled = _circled(mask, ocr(image, upright=True), plain)
        for row in rows:
            if row['number'] in circled and row.get('mark') in ('对', '错') and not row.get('ids'):
                row.update(
                    mark='看不清',
                    correction='',
                    evidence='彩笔只圈了印刷题号，原记录所说的彩色勾叉无法支持黑笔批改。',
                )
                for claim in plain[row['number']]:
                    result['note'] = (result.get('note') or '').replace(
                        claim, f'第{row["number"]}题题号被圈出，对错待核'
                    )
                warnings.append(f'第{row["number"]}题只核到圈题号，已撤下缺少依据的黑笔判定。')
    boxes = grade.red_marks(mask)
    boxes.extend(result.get('bottom_ink_boxes') or [])
    regions = []
    readings = None
    if grid and len(boxes) == result.get('red_marks'):
        from .margin_choices import reconcile
        readings = ocr(image, upright=True)
        warnings.extend(reconcile(result, image, mask, boxes, rows, readings))
        rows = _rows(result)
    if suspects and len(boxes) == result.get('red_marks'):
        ids = {i for row in suspects for i in row['ids']}
        regions = _margin_regions(image, mask, boxes, ids, [int(row['number']) for row in rows], readings)
    pending = False
    if regions:
        saved = _observe(image, mask, regions, key, settings, allow_model, deadline)
        pending = any(saved.get(str(k), {}).get('number') != str(n) for n, k, _, _, _ in regions)
        if pending:
            warnings.append('选项旁的浅红字母尚未完成复读，本轮保留原题材料。')
        warnings.extend(_apply(rows, regions, saved))
        result['margin_ink_reads'] = saved
    if warnings:
        result['mark_warnings'] = list(dict.fromkeys([*(result.get('mark_warnings') or []), *warnings]))
    result['margin_ink_checked'] = 0 if pending else grade.MARGIN_INK_VERSION
    return result
