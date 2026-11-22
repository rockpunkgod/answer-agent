"""Read printed cloze option tables and their handwritten corrections in the same row."""
import re
from concurrent.futures import ThreadPoolExecutor
from statistics import median

import numpy as np
from PIL import Image, ImageDraw

from .grading import GradeError, _json, _url, chat, mark_ink, red_marks
from .vision import ocr


def _cloze_table(image):
    """Locate one printed cloze option grid with a numbered A column and a continuous B column."""
    rows = sorted(ocr(image), key=lambda r: r[0][1])
    titles = [b for b, t, _ in rows if '完形填空' in t]
    if len(titles) != 1:
        return None
    title = titles[0]
    options, ends, numbers = [], [], []
    for (x, y, right, bottom), text, _ in rows:
        if y <= title[3]:
            continue
        mid = (y + bottom) / 2
        if re.match(r'^B\s*[.．]\s*[a-zA-Z]', text):
            options.append((x, mid))
        if re.match(r'^D\s*[.．]\s*[a-zA-Z]', text):
            ends.append((x, mid))
        match = re.match(r'^(\d+)\s*[.．、]?\s*A\s*[.．]', text)
        if match:
            numbers.append((int(match[1]), x, mid))
    if len(numbers) < 3 or len(options) < 3 or len(ends) != len(options):
        return None
    options.sort(key=lambda r: r[1])
    step = median(b[1] - a[1] for a, b in zip(options, options[1:]))
    if step <= 0 or any(abs(b[0] - a[0]) > step or not 0.6 * step < b[1] - a[1] < 1.5 * step
                        for a, b in zip(options, options[1:])):
        return None  # another grid, or OCR missed a row
    # Allow a slanted photograph and leading digits clipped off at the paper edge.
    first, ax, ay = numbers[0]
    offset = options[0][1] - ay
    if abs(offset) >= step or ax >= options[0][0]:
        return None
    for number, x, y in numbers:
        i = min(range(len(options)), key=lambda i: abs(options[i][1] - y - offset))
        if x >= options[i][0] or abs(options[i][1] - y - offset) > 0.55 * step:
            return None
        if first + i != number and not (x == 0 and str(first + i).endswith(str(number))):
            return None
    table_top = max(0, int(min(ay, options[0][1]) - step))
    bottom = min(image.height, int(options[-1][1] + 2 * step))
    # Use the ink on the answer table itself. A printed green banner elsewhere
    # on #117 outweighed all four pale red corrections when counting whole-page pixels.
    grid = image.crop((0, table_top, image.width, bottom))
    mask, colour = mark_ink(grid)
    assigned = np.zeros(mask.shape, dtype=np.int32)
    ends.sort(key=lambda r: r[1])
    lines = []
    for (x, y), (right, end_y) in zip(options, ends):
        if right <= x or abs(end_y - y) > 2 * step:
            return None
        lines.append((x, y - table_top, (end_y - y) / (right - x)))
    for x, y, right, end in red_marks(mask):
        region = mask[y:end, x:right]
        ys, xs = np.nonzero(region)
        if not len(xs):
            continue
        nearest = np.zeros(xs.shape, dtype=np.int32)
        distance = np.full(xs.shape, 0.55 * step)
        xs, ys = xs + x, ys + y
        for i, (cx, cy, slope) in enumerate(lines, 1):
            dy = abs(ys - (cy + (xs - cx) * slope))
            closer = dy < distance
            nearest[closer] = i
            distance[closer] = dy[closer]
        counts = np.bincount(nearest, minlength=len(lines) + 1)[1:]
        peak = counts.max()
        if peak >= 20:
            # One connected mark can cross a row or join the next correction.
            # Keep rows containing a substantial share of this mark's strokes.
            if end - y < 1.6 * step:
                hits = [int(counts.argmax())]
            else:
                hits = [i for i, count in enumerate(counts) if count >= max(20, 0.35 * peak)]
            distances = [abs(ys - (lines[i][1] + (xs - lines[i][0]) * lines[i][2])) for i in hits]
            assigned[ys, xs] = np.array(hits)[np.argmin(distances, axis=0)] + 1
    if not assigned.any():
        return None
    r, g, b = np.asarray(grid, dtype=np.int16).transpose(2, 0, 1)
    if colour == '紫':
        chroma = np.minimum(r, b) - g
    else:
        pen, a, b = {'红': (r, g, b), '绿': (g, r, b), '蓝': (b, r, g)}[colour]
        chroma = pen - np.maximum(a, b)
    closeups = {}
    for i in np.unique(assigned):
        if i == 0:
            continue
        ys, xs = np.nonzero(assigned == i)
        left, right = max(0, xs.min() - 12), min(grid.width, xs.max() + 13)
        top, bottom = max(0, ys.min() - 8), min(grid.height, ys.max() + 9)
        ink = assigned[top:bottom, left:right] == i
        # The dilated binary mask locates ink but fills the small openings in
        # handwritten B's. Render the original colour strength within the mask.
        strength = chroma[top:bottom, left:right].astype(float)
        strength -= np.median(strength)
        scale = max(1., np.percentile(strength[ink], 95))
        intensity = np.where(ink, 255 * (1 - np.clip(strength / scale, 0, 1)), 255).astype('uint8')
        only = Image.fromarray(intensity).convert('RGB')
        context = grid.crop((max(0, left - int(2 * step)), max(0, top - 5),
                             min(grid.width, right + int(step)), min(grid.height, bottom + 5)))
        closeups[first + int(i) - 1] = (only, context)
    return range(first, first + len(options)), closeups, (title[3], table_top)


def _printed_blanks(image, bounds, numbers):
    """A strip of the original passage per uniquely located printed blank, with its number outlined."""
    boxes = {}
    for box, text, _ in ocr(image):
        if bounds[0] < box[1] < bounds[1] and text.strip() in numbers:
            boxes.setdefault(text.strip(), []).append(box)
    strips, located = [], set()
    for n, matches in boxes.items():
        if len(matches) != 1:
            continue
        x, y, right, end = matches[0]
        h = max(10, end - y)
        top, bottom = max(bounds[0], y - 2 * h), min(bounds[1], end + 2 * h)
        strip = image.crop((0, top, image.width, bottom))
        draw = ImageDraw.Draw(strip)
        draw.rectangle((x - 3, y - top - 2, right + 3, end - top + 2), outline='blue', width=2)
        strips.append((n, strip))
        located.add(n)
    if not strips:
        return None, located
    out = Image.new('RGB', (image.width + 50, sum(s.height + 5 for _, s in strips)), 'white')
    y = 0
    for n, strip in strips:
        ImageDraw.Draw(out).text((3, y + strip.height // 2), '#' + n, fill='blue', font_size=19)
        out.paste(strip, (50, y))
        y += strip.height + 5
    return out, located


def _has_written_b(ink):
    """An A–D correction with two enclosed, vertically stacked bowls on the same stem."""
    import cv2
    gray = np.asarray(ink.convert('L'))
    previous = None
    for threshold in (120, 150, 180):
        contours, hierarchy = cv2.findContours((gray < threshold).astype('uint8'),
                                                cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        by_parent = {}
        for i, contour in enumerate(contours):
            parent = hierarchy[0, i, 3]
            if parent >= 0 and cv2.contourArea(contour) >= 5:
                by_parent.setdefault(parent, []).append(cv2.boundingRect(contour))
        found = None
        for parent, holes in by_parent.items():
            if len(holes) != 2:
                continue
            (ax, ay, aw, ah), (bx, by, bw, bh) = sorted(holes, key=lambda box: box[1])
            x, y, w, h = cv2.boundingRect(contours[parent])
            if ay + ah > by + 1 or min(ax + aw, bx + bw) - max(ax, bx) < 0.25 * min(aw, bw):
                continue
            if min(ah, bh) >= 0.1 * h and h >= 0.9 * w:
                found = (x, y, w, h)
                if previous and abs(x - previous[0]) + abs(y - previous[1]) <= max(4, 0.2 * h):
                    return True
        previous = found
    return False


def _read_mark(views, settings):
    prompt = """两张是同一行批改。第一张只保留这一行的批改色笔，按原笔画浓淡在白底显示为深色。第二张为含学生原选、印刷选项、彩笔订正的原始照片特写。
逐笔对照两张图，辨认彩笔手写的订正。第一张单独出现一个清楚的 A、B、C 或 D 就表示错并订正为该字母，即使看不到划线。划掉原选的笔画和旁边的订正字母要分开。叉或划掉原选但没有订正字母仍为错。
只有勾为对；装饰或普通笔迹为未批改；拿不准为看不清。再从第二张照抄被划掉或被订正的学生手写原选，排除有点号、紧接单词的印刷选项字母。学生的旧涂黑字团也不等于最终原选。看不清原选写 ?。
只输出 JSON：{"mark":"对/错/未批改/看不清","correction":"看得到的订正字母，没有就留空","student":"学生手写的原选字母或 ?"}"""
    content = [{'type': 'image_url', 'image_url': {'url': _url(v, min(4, max(1, 480 / v.width)))}} for v in views]
    value = _json(chat(settings, [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': content}]))
    if not isinstance(value, dict) or value.get('mark') not in ('对', '错', '未批改', '看不清'):
        return None
    correction = str(value.get('correction') or '').strip().upper()
    if correction not in ('A', 'B', 'C', 'D') or value['mark'] != '错':
        correction = ''
    if correction != 'B' and _has_written_b(views[0]):
        value['mark'], correction = '错', 'B'
    student = str(value.get('student') or '').strip().upper()
    return value['mark'], correction, student if student in ('A', 'B', 'C', 'D') else '?'


def _read_printed(excerpts, settings):
    prompt = ('每条都是同一张完形试卷正文的局部，左边的编号对应框住的印刷空号。每条只读蓝框所在的那个空，'
              '各抄空前、空后紧挨的 3 到 8 个英文词。顺着同一印刷行读，行尾才换行。'
              '输出 {"rows":[{"number":1,"before":"...","after":"..."}]}。')
    value = _json(chat(settings, [{'role': 'user', 'content': [
        {'type': 'text', 'text': prompt}, {'type': 'image_url', 'image_url': {'url': _url(excerpts)}}]}]))
    rows = value.get('rows') if isinstance(value, dict) else None
    return {str(r.get('number')): r for r in rows if isinstance(r, dict)} if isinstance(rows, list) else {}


def read(image, settings):
    """Read marks with the printed row intact. Two touching corrections can belong to different rows."""
    table = _cloze_table(image)
    if table is None:
        return None
    expected, closeups, bounds = table
    # Keep the language model reading the passage away from deciding whether a
    # black self-edit is a red correction. Each mark has its own isolated pixels.
    prompt = """只抄题面和学生原选。other_marking 写这张完形选项表之外确实要判读的英语作业批改所在的篇名和位置，没有则填空字符串。背景中的其他学科书页、印刷色字、英语正文划重点都不算批改。
students 按选项表的印刷顺序抄每行学生自己原选的字母，遇到彩笔订正仍抄原选，没填留空，看不清填 ?。
rows 只写指定的几个题号。回到正文，定位到印刷的对应空号，各抄该空前后紧挨的 3 到 8 个英文词。
options 照抄同题号的四个印刷选项。只读照片。输出 JSON：
{"other_marking":"","material":"文章开头的英文","students":["A","B"],"rows":[{"number":1,"before":"空前原文","after":"空后原文","options":"A. ... B. ... C. ... D. ..."}]}"""
    wanted = '、'.join(map(str, sorted(closeups)))
    content = [{'type': 'image_url', 'image_url': {'url': _url(image)}}, {'type': 'text',
                'text': f'选项表为 {expected.start} 至 {expected.stop - 1}，只抄第 {wanted} 空的原文和选项。'}]
    excerpts, located = _printed_blanks(image, bounds, {str(n) for n in closeups})
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix='u2-option') as pool:
        printed = pool.submit(_read_printed, excerpts, settings) if excerpts is not None else None
        readings = {n: pool.submit(_read_mark, crop, settings) for n, crop in closeups.items()}
        value = _json(chat(settings, [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': content}]))
        marks = {n: future.result() for n, future in readings.items()}
        try:
            anchors = printed.result() if printed else {}
        except (GradeError, ValueError):
            anchors = {}
    if not isinstance(value, dict) or str(value.get('other_marking') or '').strip() not in ('', '无', '没有'):
        return None
    students, rows = value.get('students'), value.get('rows')
    if not isinstance(students, list) or len(students) != len(expected):
        students = ['?'] * len(expected)
    if not isinstance(rows, list):
        rows = []
    by_number = {str(r.get('number')): r for r in rows if isinstance(r, dict)}
    items = []
    for n, student in zip(expected, students):
        student = str(student or '').strip().upper()
        student = student if student in ('', 'A', 'B', 'C', 'D') else '?'
        if n in marks and marks[n] is None:
            marks[n] = _read_mark(closeups[n], settings) or ('看不清', '', '?')
        mark, correction, local_student = marks.get(n, ('未批改' if student else '未作答', '', student))
        if mark == '错' and correction and local_student == correction:
            # A close-up may copy the correction twice. Use the independent page
            # reading only when it distinguishes the original, otherwise leave it unknown.
            local_student = student if student and student != correction else '?'
        student = local_student
        row = by_number.get(str(n), {})
        anchor = anchors.get(str(n), {})
        located_here = str(n) in located and bool(anchor.get('before') and anchor.get('after'))
        if located_here:
            row = dict(row, before=anchor['before'], after=anchor['after'])
        items.append(dict(number=str(n), student=student, mark=mark, correction=correction,
                          evidence='按印刷选项行分离批改笔迹并读特写', located=located_here, ids=[], hint='',
                          **{k: str(row.get(k) or '').strip()[:250] for k in ('before', 'after', 'options')}))
    return dict(materials=[dict(material=str(value.get('material') or '完形填空')[:120],
                                type='完形填空', items=items)], note='按原图选项表逐行核对', red_marks=len(closeups))
