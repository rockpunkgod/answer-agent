"""Recover printed blank positions and illustrated choices from the selected original."""

import hashlib
import json
import logging
import re
import time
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


def scope_reading_pages(catalog, task):
    """Drop an adjacent exercise only when its own heading accounts for every question on its page."""
    if task.get('type') != '阅读理解':
        return
    wanted = question_numbers(task.get('targets') or '')
    covered, neighbours = set(), set()
    heading = re.compile(r'第\s*(\d+)\s*[至到]\s*(\d+)\s*[題题]\s*[为為]\s*[題题][組组]')
    for photo in catalog:
        n = photo.get('image_number')
        text = photo.get('text') or ''
        if n not in (task.get('images') or []):
            continue
        matches = list(heading.finditer(text))
        if len(matches) != 1:
            continue
        m = matches[0]
        if re.search(r'(?:[A-Za-z]+[ ,]+){4}[A-Za-z]+', text[:m.start()]):
            continue
        first, last = map(int, m.groups())
        if last < first or last > 999:
            continue
        printed = set(_question_blocks(text))
        group = set(range(first, last + 1))
        if printed != group:
            continue
        covered.update(wanted & printed)
        if wanted.isdisjoint(printed):
            neighbours.add(n)
    if wanted and covered == wanted and neighbours:
        task['images'] = [n for n in task['images'] if n not in neighbours]


def _stems(words):
    return {
        n: ' '.join(OPTION.split(block, maxsplit=1)[0].split())
        for n, block in _question_blocks(words).items()
        if block
    }


def _text_key(words):
    return re.sub(r'[^a-z0-9]', '', words.lower())


@lru_cache(maxsize=24)
def _marked_stems(path, size, modified, *, clear_rule=False):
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
        if clear_rule:
            # Removing only the horizontal ink leaves every character above the rule intact.
            draw.rectangle((int(x), int(y), int(x + width - 1), int(y + height - 1)), fill='white')
            found = True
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
        if original[n] and not re.search(r'_{2,}|\bGAP\b', original[n], re.I)
    }
    if not wanted:
        return []
    path = Path(photo['image_path'])
    stat = path.stat()
    marked = _marked_stems(str(path), stat.st_size, stat.st_mtime_ns)
    result = []
    for n in sorted(wanted):
        stem = marked.get(n, '')
        if stem.count('GAP') != 1:
            continue
        left, right = stem.split('GAP')
        expected = _text_key(left + right)
        actual = _text_key(original[n])
        if expected != actual:
            # A thin rule can be misread as a letter. Confirm by erasing only the rule,
            # and require the one extra glyph to have been at that exact location.
            pos = len(_text_key(left))
            if len(actual) != len(expected) + 1 or actual[:pos] + actual[pos + 1:] != expected:
                continue
            cleared = _marked_stems(str(path), stat.st_size, stat.st_mtime_ns, clear_rule=True)
            if _text_key(cleared.get(n, '')) != expected:
                continue
        result.append(f'图{photo["image_number"]}第{n}题 {stem.replace("GAP", " ____ ").strip()}')
    return result


def _quadrants(page, number, *, rows=None):
    if rows is None:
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


def _station(box, contours, radius, cores):
    x0, y0, x1, y1 = box
    dots = []
    for contour in contours:
        x, y, width, height = cv2.boundingRect(contour)
        cx, cy = x + width / 2, y + height / 2
        if (
            max(width, height) <= y1 - y0
            and min(width, height) >= 1.5 * radius
            and min(width, height) / max(width, height) > 0.68
            and y0 <= cy <= y1
            and min(abs(cx - x0), abs(cx - x1)) < 2 * (y1 - y0)
            and not x0 <= cx <= x1
        ):
            dots.append((cx, cy))
    if not dots:
        # Thin attached lines can elongate a dot, and OCR can include its edge in a name.
        margin = (y1 - y0) / 6
        dots = [
            (x, y)
            for x, y in cores
            if y0 <= y <= y1
            and min(abs(x - x0), abs(x - x1)) < 2 * (y1 - y0)
            and not x0 + margin < x < x1 - margin
        ]
    return tuple(round(i) for i in dots[0]) if len(dots) == 1 else None


def _route_trace(gray, origin, stations, radius):
    """Remove the start dot and check whether the two branches still join in the original ink."""
    cx, cy = origin
    yy, xx = np.ogrid[: gray.shape[0], : gray.shape[1]]
    dx = xx - cx
    distances = dx * dx + (yy - cy) ** 2
    ring = (distances >= (radius + 1) ** 2) & (distances <= (radius * 1.3) ** 2)
    readings = []
    for threshold in (155, 185):
        labels = cv2.connectedComponents((gray < threshold).astype('uint8'))[1]
        component = labels[cy, cx]
        if not component:
            return None
        visits = tuple((name, bool(labels[y, x] == component)) for name, (x, y) in stations)
        connected = (labels == component).astype('uint8')
        connected[distances < radius * radius] = 0
        branches = cv2.connectedComponents(connected)[1]
        left = set(branches[ring & (dx < -radius * 0.4)]) - {0}
        right = set(branches[ring & (dx > radius * 0.4)]) - {0}
        if len(left & right) == 1 and left == right:
            readings.append(('闭合', '', visits))
        elif bool(left) != bool(right) and len(left | right) == 1:
            readings.append(('单侧', '左' if left else '右', visits))
        else:
            return None
    return readings[0] if readings[0] == readings[1] else None


def _route_details(tile, item):
    start = item['start']
    rows = ocr(tile, upright=True, tight_lines=True)
    names = [box for box, text, _ in rows if _text_key(start) and _text_key(text) == _text_key(start)]
    if len(names) != 1:
        return None
    w, h = tile.size
    short = min(w, h)
    radius = max(2, round(short / 130))
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (radius, radius))
    gray = np.asarray(tile.convert('L'))
    mask = cv2.morphologyEx((gray < 145).astype('uint8'), cv2.MORPH_OPEN, kernel)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    thickness = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    _, _, _, centers = cv2.connectedComponentsWithStats((thickness >= max(2.5, radius)).astype('uint8'))
    cores = centers[1:]
    origin = _station(names[0], contours, radius, cores)
    if not origin:
        return None
    stations = []
    for box, text, _ in rows:
        if _text_key(text) != _text_key(start) and re.fullmatch(r'[A-Z][a-z]+(?:[ -][A-Z][a-z]+)+', text):
            pt = _station(box, contours, radius, cores)
            if pt and pt != origin:
                stations.append((text, pt))
    trace = _route_trace(gray, origin, stations, max(5, round((names[0][3] - names[0][1]) * 0.85)))
    if not trace:
        return None
    topology, side, visits = trace
    if topology == '闭合':
        side = _paired_arrow_direction(origin, rows, w, h, short, mask, contours)
        shape = '闭合回到起点'
    elif item['loop'] == '开放' and item['first'] == side:
        shape = '开放，线路从起点仅向一侧延伸'
    else:
        return None
    first = '初段向图' + side if side else '初段方向未核实'
    stops = ''.join(
        '，' + name + (' 的标点与起点有线相连' if linked else ' 的标点与起点没有连线')
        for name, linked in visits
    )
    return f'{start}起，{first}，{shape}{stops}（原图连线核实）。'


def _paired_arrow_direction(origin, rows, w, h, short, mask, contours):
    """Find two independent arrowheads on opposite sides of the marked stop."""
    cx, cy = origin
    strong = cv2.dilate(mask, np.ones((3, 3), np.uint8))
    sides = {-1: [], 1: []}
    for contour in contours:
        x, y, width, height = cv2.boundingRect(contour)
        ax, ay = x + width / 2, y + height / 2
        if not (
            short * 0.025 < min(width, height)
            and max(width, height) < short * 0.115
            and abs(ax - cx) < 0.31 * w
            and abs(ay - cy) < 0.26 * h
        ):
            continue
        if any(b[0] <= ax <= b[2] and b[1] <= ay <= b[3] for b, _, _ in rows):
            continue
        hull = cv2.convexHull(contour)
        perimeter = cv2.arcLength(hull, True)
        votes = set()
        for fraction, pixels in ((0.095, mask), (0.08, strong)):
            tri = cv2.approxPolyDP(hull, perimeter * fraction, True).reshape(-1, 2)
            if len(tri) != 3:
                continue
            # The two inked arms meet at the tip. The opposite triangle edge crosses empty space.
            support = []
            for i in range(3):
                a, b = tri[(i + 1) % 3], tri[(i + 2) % 3]
                points = np.linspace(a * 0.23 + b * 0.77, a * 0.77 + b * 0.23, 11).round().astype(int)
                support.append(pixels[points[:, 1], points[:, 0]].mean())
            empty, arm, _ = np.argsort(support)
            if support[empty] > 0.25 or support[arm] < 0.65:
                continue
            dx = tri[empty, 0] - (tri[(empty + 1) % 3, 0] + tri[(empty + 2) % 3, 0]) / 2
            if abs(dx) > width * 0.24:
                votes.add('右' if dx > 0 else '左')
        if len(votes) == 1:
            sides[-1 if ax < cx else 1].append(((ax - cx) ** 2 + (ay - cy) ** 2, votes.pop()))
    if not all(sides.values()):
        return ''
    left, right = (min(side)[1] for side in sides.values())
    return left if left == right else ''


def _figures(photo, n, settings, *, route=''):
    from .checked_papers import fingerprint
    from .locking import resource_lock

    digest = fingerprint(photo)
    if not digest:
        return None
    view = 'route-v4:' + route if route else 'grid-v1'
    key = hashlib.sha256(f'{view}:{digest}:{n}:{settings.u2_model}'.encode()).hexdigest()
    cached = settings.data_dir / 'u2-grade' / ('figure-' + key + '.json')
    with resource_lock(cached.with_suffix('.lock'), timeout=3):
        return _read_figures(photo, n, settings, cached, digest, route)


def _read_figures(photo, n, settings, cached, digest, route):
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
            text='请只描述四张选择题插图中看得见的主体、数量、形状、方位和印着的字。每张一句中文；不能辨清的写看不清。黑白图只写形状与明暗，重复物体数量不清写多个，不推测材质、颜色或用途。只返回 JSON，键 A、B、C、D，值为各图描述。',
        )
    ]
    if route:
        content = [
            dict(
                type='text',
                text='只观察箭头，不解题。题干用于确定要从哪里开始读：'
                + route
                + '。先在每幅图找到起点，分别检查左右两支线上最靠近它的箭头尖端；沿尖端离开起点的方向走。每幅图独立填写 JSON：键为 A/B/C/D，每项为对象，start=起点地名，first=第一段朝图左还是图右（只填左/右/上/下/不清），path=一句话说明线经过的地点以及最后落在哪里，loop=闭合/开放/不清。若该地点的点不接在线上，写清。不要列背景地名。',
            )
        ]
    for letter, tile in zip('ABCD', tiles):
        content.extend(
            [
                dict(type='text', text=f'原卷选项 {letter}'),
                dict(type='image_url', image_url={'url': grading._url(tile)}),
            ]
        )
    deadline = time.monotonic() + min(75, settings.u2_timeout_seconds)
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining < 1:
            return None
        try:
            value = grading._json(
                grading.chat(
                    settings,
                    [dict(role='user', content=content)],
                    attempts=1,
                    effort='none',
                    timeout=min(55, remaining),
                )
            )
        except grading.RetryableGradeError:
            if attempt:
                raise
            continue
        if isinstance(value, dict) and set(value) == set('ABCD'):
            break
    else:
        return None
    if route and isinstance(value, dict) and set(value) == set('ABCD'):
        labels = {}
        for letter, item in value.items():
            if (
                not isinstance(item, dict)
                or item.get('first') not in ('左', '右', '上', '下', '不清')
                or item.get('loop') not in ('闭合', '开放', '不清')
            ):
                return None
            if not all(isinstance(item.get(k), str) and 0 < len(item[k]) <= 150 for k in ('start', 'path')):
                return None
            trace = _route_details(tiles['ABCD'.index(letter)], item)
            labels[letter] = trace or (
                f'{item["start"]}起；U2 单次读图记录（原图连线未能交叉核实）：'
                f'首段{item["first"]}，线路{item["loop"]}，{item["path"]}'
            )
        value = labels
    if (
        isinstance(value, dict)
        and set(value) == set('ABCD')
        and all(isinstance(v, str) and 0 < len(v.strip()) <= 300 for v in value.values())
    ):
        grading._save_cache(cached, dict(sha256=digest, number=n, options=value))
        return value
    return None


def _visible_hands(description):
    # A single still-image caption can switch between the viewer's and the person's left.
    # Preserve which objects are held together without asserting anatomical handedness.
    hands = {}
    def replace(match):
        return hands.setdefault(match[0], '另一只手' if hands else '一只手')
    return re.sub(r'[左右]手(?=中?[握持拿提捏举擎抓执])', replace, description)


def _figure_caption(value, stem):
    value = _visible_hands(value)
    # Repeated objects in a small crop are easy to double-count. Keep an exact quantity
    # only as a visibly qualified observation when the question actually asks for one.
    counts = re.compile(r'(?:约|大约)?([零一二两三四五六七八九十百\d]+)(?=[个件枚只口根颗座条盏把面支层排])')
    asks_count = re.search(r'\b(?:how many|number of|count|exactly|quantity)\b', stem, re.I)
    def quantity(m):
        if m[1] in ('一', '二', '两', '1', '2'):
            return m[0]
        return '据单次读图约' + m[1] if asks_count else '多'
    return counts.sub(quantity, value)


def original_pages_available(settings, probe):
    from .writing_units import official

    return (settings.writing_vision and official(settings) and isinstance(probe, dict)
            and probe.get('available') is True and probe.get('model') == settings.answer_model
            and probe.get('base_url') == settings.deepseek_base_url)


def page_content(payload, pages, text, *, gap=False, reading_figures=None):
    from .writing_units import image_part

    content = [dict(type='text', text=text)]
    catalog = {p['image_number']: p for p in payload['image_catalog']}
    for number, questions in pages.items():
        photo = catalog[number]
        label = '、'.join(map(str, questions))
        if gap:
            scope = '第' + label + '空' if label else '本篇'
            caption = (f'原图{number}，用于核对{scope}。按印刷空号、栏目和前后句的位置核对，'
                       '从本篇 A–G 中找选项；区分手写作答、批改和印刷文字，缺页时结合其他已附页。')
        elif reading_figures is not None:
            caption = (f'原图{number}，用于阅读第{label}题。按题干和印刷位置核对 A–D，'
                       '把题页和同篇原文对上；同页其他文章、手写圈画与批改分别辨认。')
        else:
            caption = (f'原图{number}，用于第{label}题。按印刷题号和 A–D 字母定位，'
                       '直接核对图形、图中文字和选项对应关系。')
        try:
            with _load(photo['image_path']) as source:
                page = upright(source).convert('RGB')
            image = image_part(page, 2200)
        except (OSError, ValueError, RuntimeError) as error:
            if not gap and reading_figures is None:
                raise
            log.warning('第 %s 张题面原图未能读取：%s', number, error)
            content.append(dict(type='text', text=f'原图{number}未能附上，请结合该页已有的印刷片段。'))
            continue
        content.extend([dict(type='text', text=caption), image])
        diagram_questions = questions if reading_figures is None else reading_figures.get(number, [])
        if gap or not diagram_questions:
            continue
        page.thumbnail((2200, 2200))
        try:
            rows = ocr(page, upright=True, tight_lines=True)
            for n in diagram_questions:
                tiles = _quadrants(page, n, rows=rows)
                for letter, tile in zip('ABCD', tiles):
                    content.append(dict(type='text', text=f'原图{number}第{n}题，印刷选项 {letter} 的局部。'))
                    content.append(image_part(tile, 2200))
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning('阅读配图局部提取未完成，已保留原页：%s', type(exc).__name__)
    return content if any(part['type'] == 'image_url' for part in content) else None


def notes(payload, task, settings, warn, *, original_pages=None):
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
        elif kind == '阅读理解':
            for n, block in _question_blocks(words).items():
                bank = OPTION.search(block)
                if n not in wanted or not bank:
                    continue
                # A question about a picture can still have four complete textual answers.
                labels = list(OPTION.finditer(block))
                neighbours = {
                    (a[1] or a[2], b[1] or b[2])
                    for a, b in zip(labels, labels[1:])
                    if not block[a.end() : b.start()].strip()
                }
                stem = ' '.join(block[: bank.start()].split())
                grid = bool(neighbours and (PICTURE.search(stem) or {('A', 'B'), ('C', 'D')} <= neighbours))
                if original_pages is not None:
                    referenced = re.search(r'\b(?:shown|marked|located|labelled|labeled|indicated)\b'
                                           r'[^.?]{0,40}\b(?:map|diagram|figure|graph|picture)\b', stem, re.I)
                    if grid or referenced:
                        original_pages.setdefault(photo['image_number'], []).append(n)
                        continue
                if not grid:
                    continue
                title = f'图{photo["image_number"]}第{n}题'
                try:
                    route = stem if re.search(r'\b(?:route|journey|itinerary|path)\b', stem, re.I) else ''
                    opts = _figures(photo, n, settings, route=route)
                except Exception as exc:
                    log.warning('Figure read failed: %s', type(exc).__name__)
                    opts = None
                if opts:
                    if not route:
                        opts = {letter: _figure_caption(value, stem) for letter, value in opts.items()}
                        if re.search(r'\b(?:which hand|left.hand|right.hand|handed)\b', stem, re.I):
                            notes.append(title + '所问左右手尚未独立核实。')
                    notes.append(
                        title + '（原图分格，U2 读图）：' + ' | '.join(f'{k}. {opts[k]}' for k in 'ABCD')
                    )
                else:
                    warn(title + '的配图选项未能辨清，已在送模材料中注明。')
                    notes.append(title + '为配图题，四幅选项图像尚未辨清。')
    return '\n'.join(notes)
