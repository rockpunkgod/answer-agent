"""Read printed cloze option tables and their handwritten corrections in the same row."""
import re
from statistics import median

import numpy as np
from PIL import Image

from .grading import MARKS, _json, _url, chat, mark_ink, red_marks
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
    top = max(0, int(min(ay, options[0][1]) - step))
    bottom = min(image.height, int(options[-1][1] + 2 * step))
    # Use the ink on the answer table itself. A printed green banner elsewhere
    # on #117 outweighed all four pale red corrections when counting whole-page pixels.
    grid = image.crop((0, top, image.width, bottom))
    mask, colour = mark_ink(grid)
    marked = np.zeros_like(mask)
    candidates = set()
    ends.sort(key=lambda r: r[1])
    lines = []
    for (x, y), (right, end_y) in zip(options, ends):
        if right <= x or abs(end_y - y) > 2 * step:
            return None
        lines.append((x, y - top, (end_y - y) / (right - x)))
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
                candidates.add(first + int(counts.argmax()))
            else:
                candidates.update(first + i for i, count in enumerate(counts) if count >= max(20, 0.35 * peak))
            marked[y:end, x:right] |= region
    if not candidates:
        return None
    enhanced = np.array(grid.convert('L').convert('RGB'))
    enhanced[marked] = (215, 0, 0)
    return Image.fromarray(enhanced), range(first, first + len(options)), candidates


def read(image, settings):
    """Read marks with the printed row intact. Two touching corrections can belong to different rows."""
    table = _cloze_table(image)
    if table is None:
        return None
    grid, expected, candidates = table
    prompt = """第一张是作业原图，第二张是同一张图的选项表放大，检测到的批改色笔以鲜红显示。逐行对齐印刷题号和 A/B/C/D 选项，倾斜的行要顺着印刷文字看。
只抄看得见的手写原选、批改符号、订正字母。彩印、页眉、背景、圈出的正文单词、学生自己用同色笔涂改重写都不算错题。
彩笔划掉原选并在旁边写了字母，按所在选项行记错和订正。只有叉没有订正字母也记错。无批改填未批改或未作答。
只对标错的题，回第一张图查正文对应的印刷空号，各抄空前和空后紧挨的 3 到 8 个英文词，再照抄这一行四个选项。其他行这三个字段留空。不能自己做题或根据文意猜笔迹。
如果原图上还有另一篇需要批改的英文练习、选项表外另有批改、另有未高亮的批改笔迹，或选项表与题号不能一一对应，填 single=false。
只输出 JSON：{"single":true,"material":"本篇开头的英文","items":[{"number":1,"student":"原选字母，看不清填?，空着填空字符串","mark":"对/错/未批改/未作答/看不清","correction":"只抄订正字母，没有或看不清就留空","before":"空前原文","after":"空后原文","options":"该行印刷的 A. ... B. ... C. ... D. ..."}]}"""
    content = [{'type': 'image_url', 'image_url': {'url': _url(view)}} for view in
               (image, grid)]
    rows_with_ink = '、'.join(map(str, sorted(candidates)))
    content.append({'type': 'text', 'text': f'选项表从 {expected.start} 到 {expected.stop - 1}；第 {rows_with_ink} 行附近有色笔，逐处辨认。其余行只抄学生答案。'})
    value = _json(chat(settings, [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': content}]))
    if not isinstance(value, dict):
        return None
    rows = value.get('items')
    if value.get('single') is not True or not isinstance(rows, list) or len(rows) != len(expected):
        return None
    items = []
    for n, row in zip(expected, rows):
        if not isinstance(row, dict) or str(row.get('number')) != str(n) or row.get('mark') not in MARKS:
            return None
        mark = row['mark']
        correction = str(row.get('correction') or '').strip().upper()
        if n not in candidates and mark in ('错', '对'):
            mark, correction = '未批改', ''
        if correction and (mark != '错' or not re.fullmatch('[A-D]', correction)):
            return None
        student = str(row.get('student') or '').strip().upper()
        items.append(dict(number=str(n), student=student if student in ('', 'A', 'B', 'C', 'D') else '?',
                          mark=mark, correction=correction, evidence='原图选项表逐行核对', ids=[], hint='',
                          **{k: str(row.get(k) or '').strip()[:250] for k in ('before', 'after', 'options')}))
    return dict(materials=[dict(material=str(value.get('material') or '完形填空')[:120],
                                type='完形填空', items=items)], note='按原图选项表逐行核对',
                red_marks=sum(i['mark'] in ('对', '错') for i in items))
