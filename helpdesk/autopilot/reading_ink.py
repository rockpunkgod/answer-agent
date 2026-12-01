"""Recover handwriting inside a coloured page border which encloses the exercise."""
import re
import logging
import cv2
import numpy as np

from .mark_geometry import _locations
from .vision import ocr


def printed_mark_context(image, boxes):
    """Find a single photographed reading stem immediately beside a coloured mark."""
    if not boxes:
        return {}
    question = re.compile(r'^\s*(?:[A-D][.．]?\s*(?=\d))?[(（]?\s*(\d{1,2})?[).．、）\s]*'
                          r'((?:what|which|how|why|where|when|who|according)\b.*)', re.I)
    try:
        lines = ocr(image, upright=True)
    except (OSError, ValueError, RuntimeError, cv2.error) as exc:
        logging.getLogger('autopilot').warning('原色题干定位暂不可用，继续按原图看批改笔迹：%s', type(exc).__name__)
        return {}
    stems = [(box, int(m[1]) if m[1] else None, m[2].strip()) for box, text, _ in lines
             if (m := question.match(text)) and len(m[2].split()) >= 4]
    stems.sort(key=lambda s: s[0][1])
    context = {}
    for idx, (x, y, r, b) in enumerate(boxes, 1):
        near = []
        for pos, ((left, top, _, bottom), number, text) in enumerate(stems):
            height = bottom - top
            if (left - 3 * height <= (x + r) / 2 <= left + height
                    and top - height / 2 <= (y + b) / 2 <= bottom + height / 2):
                # A printed 11 partly covered in ink was read as 1. Preserve the
                # stem but only quote its number when its neighbour corroborates it.
                numbered = number is not None and any(
                    0 <= pos + step < len(stems) and stems[pos + step][1] == number + step
                    and abs(stems[pos + step][0][0] - left) <= 2 * height for step in (-1, 1))
                near.append(f'{number}. {text}' if numbered else text)
        if len(near) == 1:
            context[idx] = near[0]
    return context


def detached_marks(mask, known=()):
    # A border can have an L-shaped footprint but a bounding box covering most of the page.
    # Use actual connected ink to distinguish a detached stroke from the border or pen.
    joined = cv2.dilate(mask.astype(np.uint8), np.ones((9, 15), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(joined, 8)
    edge = set(np.unique(np.concatenate((labels[0], labels[-1], labels[:, 0], labels[:, -1])))) - {0}
    if not edge:
        return []
    boundary = [stats[k, :4] for k in edge]
    counts = np.bincount(labels[mask], minlength=count)
    last = max((b[3] for b in known), default=0)
    areas = []
    enclosed = set()
    for k in range(1, count):
        x, y, width, height = (int(v) for v in stats[k, :4])
        box = (x, y, x + width, y + height)
        if k in edge or y < last or counts[k] < 30 or max(width, height) < 12 or box in known:
            continue
        if any(left <= x and top <= y and box[2] <= left + bw and box[3] <= top + bh for left, top, bw, bh in boundary):
            enclosed.add(k)
        if any(x < left + bw and left < box[2] and y < top + bh and top < box[3] for left, top, bw, bh in boundary):
            areas.append((k, box))
    if not enclosed:
        return []
    # Keep the same four-pixel margin that joins fragments of objects touching the edge.
    expanded = cv2.dilate(joined, np.ones((5, 5), np.uint8))
    _, groups = cv2.connectedComponents(expanded, connectivity=8)
    outside = set(np.unique(np.concatenate((groups[0][labels[0]>0], groups[-1][labels[-1]>0],
                                            groups[:, 0][labels[:, 0]>0], groups[:, -1][labels[:, -1]>0]))))
    detached = {}
    for k, (x, y, right, bottom) in areas:
        region = labels[y:bottom, x:right] == k
        if groups[y:bottom, x:right][region][0] not in outside:
            detached[k] = (x, y, right, bottom)
    return list(detached.values()) if enclosed.intersection(detached) else []


def framed_rows(image, mask, colour, boxes):
    """Locate detached strokes by printed row when the old boxes cover only the page heading."""
    if colour != '红' or not boxes:
        return {}
    candidates = detached_marks(mask, boxes)
    if not candidates:
        return {}
    readings = ocr(image, upright=True)
    stems = sorted(_locations(readings, image.width, set(range(1, 100))).items(), key=lambda pair: pair[1][1])
    if len(stems) < 2 or max(b[3] for b in boxes) > stems[0][1][1]:
        return {}
    # This repair is for a single question column. Do not project its bands onto a facing page.
    if max(b[0] for _, b in stems) >= min(b[2] for _, b in stems):
        return {}
    choices = [b for b, text, _ in readings if re.match(r'^\s*[A-D][.．、]\s*\S', text)]
    last = max((b[3] for b in choices), default=0)
    rows = {}
    for box in candidates:
        x, y, right, bottom = box
        cx, cy = (x + right) / 2, (y + bottom) / 2
        for i, (number, (left, top, _, end)) in enumerate(stems):
            below = stems[i+1][1][1] if i+1 < len(stems) else last
            if top <= cy < below and cx > left + end - top:
                row = rows.setdefault(number, dict(top=top, bottom=below, boxes=[]))
                row['top'] = min(row['top'], y)
                row['bottom'] = max(row['bottom'], bottom)
                row['boxes'].append(box)
                break
    return rows


def reading_frame_marks(image, mask, colour, boxes):
    rows = framed_rows(image, mask, colour, boxes)
    return [b for n in sorted(rows) for b in rows[n]['boxes']]


def read_framed_rows(result, image, mask, rows, first_id, ask):
    """Read the cropped question and the isolated strokes independently, keeping both observations."""
    from PIL import Image
    from .grading import GradeError, _json, _url
    from .usage import QuestionThreadPool
    jobs = []
    ids = {}
    for number in sorted(rows):
        row = rows[number]
        bounds = (0, row['top'], image.width, row['bottom'])
        jobs.append((number, '原图', image.crop(bounds)))
        # Only the detached strokes go into the independent view, with no options or passage text.
        only = np.full((row['bottom'] - row['top'], image.width), 255, np.uint8)
        ids[number] = []
        for x, y, right, bottom in row['boxes']:
            tile = only[y-row['top']:bottom-row['top'], x:right]
            tile[mask[y:bottom, x:right]] = 0
            ids[number].append(first_id)
            first_id += 1
        left = min(b[0] for b in row['boxes'])
        right = max(b[2] for b in row['boxes'])
        jobs.append((number, '分色', Image.fromarray(only[:, left:right])))

    def read(job):
        number, view, crop = job
        instruction = ('只看原图里另外写下的红色手写选项字母。忽略印刷字母和黑笔原选。' if view != '分色' else
                       '图里只有从该题分出来的红笔，在白底上显示为黑色。只读单独写的选项字母。')
        try:
            response = _json(ask(instruction + '忽略汉字批注、圈、勾和箭头；不解题。返回 JSON '
                                 '{"letter":"A/B/C/D 中的一个，无法确认或有多个就留空"}。', _url(crop)))
            letter = str(response.get('letter') or '').strip().upper()
        except (GradeError, ValueError, OSError):
            return number, view, None
        return number, view, letter if re.fullmatch('[A-D]', letter) else ''

    facts = {}
    with QuestionThreadPool(max_workers=4, thread_name_prefix='u2-row') as pool:
        for number, view, letter in pool.map(read, jobs):
            facts.setdefault(str(number), {})[view] = letter
        closeups = []
        for n, views in facts.items():
            if '' in views.values() and any(views.values()):
                # A tight original-colour view removes the printed options and preserves pen colour.
                crops = [image.crop(box) for box in rows[int(n)]['boxes']]
                strip = Image.new('RGB', (sum(c.width for c in crops) + 12 * (len(crops) + 1),
                                          max(c.height for c in crops) + 24), 'white')
                x = 12
                for crop in crops:
                    strip.paste(crop, (x, 12))
                    x += crop.width + 12
                closeups.append((int(n), '特写', strip))
        for number, view, letter in pool.map(read, closeups):
            facts[str(number)][view] = letter
    result['frame_read_pending'] = any(None in views.values() for views in facts.values())
    # The old mark IDs all belonged to the heading; a red-only hallucination there
    # is not a verdict on a reading question (e.g. a page number read as question 52).
    for material in result['materials']:
        if material.get('type') in ('阅读理解', '其他'):
            for row in material.get('items', []):
                if row.get('ids') and str(row.get('number')) not in facts and not row.get('paired_mark_verified'):
                    row.update(mark='看不清', correction='', ids=[], evidence='原编号只指向页眉，题内批改未核实。')
    for n, views in facts.items():
        matches = [row for m in result['materials'] if m.get('type') in ('阅读理解', '其他')
                   for row in m.get('items', []) if str(row.get('number')) == n]
        if len(matches) != 1:
            result.setdefault('mark_warnings', []).append(f'印刷第{n}题旁有独立红笔，原看图记录未能唯一对应这一行。')
            continue
        row, = matches
        readings = [letter for letter in views.values() if letter]
        if row.get('frame_region_ids') and None in views.values() and all(letter == row.get('correction') for letter in readings):
            # A transport failure on a later retry adds no evidence against the previous agreement.
            continue
        if len(readings) >= 2 and len(set(readings)) == 1:
            letter = readings[0]
            if not re.fullmatch('[A-D]', row.get('student') or '') or row['student'] == letter:
                row.update(student='?', original_uncertain=True)
            row.update(mark='错', correction=letter, ids=[], paired_mark_verified=False,
                       frame_region_ids=ids[int(n)], evidence=f'印刷第{n}题的独立看图结果一致，红笔写的是 {letter}。')
            row.pop('correction_unclear', None)
        else:
            row.pop('frame_region_ids', None)
            row.update(mark='看不清', correction='', ids=[], paired_mark_verified=False, correction_unclear=True,
                       evidence=f'第{n}题可见红笔，两个视角未能确认订正字母。')
            result.setdefault('mark_warnings', []).append(row['evidence'])
    result['frame_readings'] = facts


def unread_reading(result):
    if result.get('frame_read_pending'):
        return True
    if not result.get('red_marks') or result.get('reading_frame_checked'):
        return False
    rows = [i for m in result.get('materials', []) if m.get('type') in ('阅读理解', '其他') for i in m.get('items', [])]
    return any(not i.get('ids') and not i.get('correction') for i in rows)

