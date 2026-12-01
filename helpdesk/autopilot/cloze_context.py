"""Collect same-paper context for an independent cloze choice without revealing a prior answer."""
import re
import json
from difflib import SequenceMatcher
from functools import lru_cache

from .segments import task_pages

WORD = r"[A-Za-z]+(?:[-'’][A-Za-z]+)*"
LABEL = re.compile(r'(?<![A-Za-z])([A-D])\s*[.．、]\s*')
ROW = re.compile(r"^\s*(?:[().（） '\"’AXBCD×✔√]{1,6})?\s*(\d{1,3})\s*[.．、)）]?\s*(?=A\s*[.．、])")
NUMBER = re.compile(r'(?<!\d)(\d{1,3})(?!\d)')


@lru_cache(maxsize=1)
def _printed_pages():
    from .config import bundle_dir
    sheets = json.loads((bundle_dir() / 'cloze_transcripts.json').read_text(encoding='utf-8'))
    return {sheet['photo']: sheet for sheet in sheets}


def printed_page(photo):
    from .checked_papers import fingerprint
    return _printed_pages().get(fingerprint(photo))


def ink_notes(photos, numbers=()):
    """Keep individually verified handwriting available even when page grading missed the row."""
    wanted = {str(n) for n in numbers}
    notes = []
    for photo in photos:
        sheet = printed_page(photo) or {}
        for number, letter in (sheet.get('unclear_corrections') or {}).items():
            if not wanted or number in wanted:
                notes.append(f'图{photo["image_number"]}完形第{number}题：黑笔原选 {letter}，红笔订正未能辨清。')
    return '\n'.join(notes)


def checked_marks(record, photo):
    """Keep an ambiguous red glyph separate from the original student's black letter."""
    materials = record.get('materials') or []
    if not any(m.get('type') == '完形填空' and m.get('items') for m in materials):
        return record
    unclear = (printed_page(photo) or {}).get('unclear_corrections') or {}
    if not unclear:
        return record
    checked = []
    for material in materials:
        if material.get('type') == '完形填空':
            items = [dict(item, student=unclear[str(item['number'])], correction='', mark='看不清',
                          evidence='已对照本题原图确认黑笔原选，旁边的红字无法确认为订正选项')
                     if str(item.get('number')) in unclear else item for item in material.get('items') or []]
            material = dict(material, items=items)
        checked.append(material)
    return dict(record, materials=checked)


def checked_items(sheet, wanted):
    """Take the sentence and all four labelled choices from the same photographed exercise."""
    result = {}
    for n in sorted(wanted & sheet['options'].keys(), key=int):
        tag = '[' + n + ']'
        rows = [i for i,s in enumerate(sheet['sentences']) if tag in s]
        options = _options(sheet['options'][n])
        if len(rows) == 1 and options:
            i = rows[0]
            sentence = sheet['sentences'][i]
            if sentence.count(tag) == 1:
                # Keep the neighbouring narrative, and distinguish THIS slot from the other blanks.
                window = ' '.join(sheet['sentences'][max(0, i-5):i+4])
                mask = lambda s: re.sub(r'\[\d+\]', '…', s.replace(tag, '____'))
                result[n] = dict(passage=mask(window), stem=mask(sentence), options=options)
    return result


def _options(text):
    if isinstance(text, dict):
        if set(text) != set('ABCD') or not all(isinstance(v, str) for v in text.values()):
            return {}
        text = '\n'.join(f'{k}. {text[k]}' for k in 'ABCD')
    labels = list(LABEL.finditer(text or ''))
    if ''.join(m[1] for m in labels) != 'ABCD' or text[:labels[0].start()].strip():
        return {}
    options = {}
    for i, label in enumerate(labels):
        end = labels[i + 1].start() if i < 3 else len(text)
        value = text[label.end():end].strip()
        value = re.sub(r'(?:\s+[×√X]|\s*[\u3400-\u9fff，、]{1,12})\s*$', '', value)
        if not re.fullmatch(WORD + r'(?:\s+' + WORD + r'){0,7}', value):
            return {}
        if any(w in ('X', 'A', 'B', 'C', 'D') for w in value.split()[1:]):
            return {}
        options[label[1]] = ' '.join(value.split())
    return options if len(set(v.lower() for v in options.values())) == 4 else {}


def _page(text):
    """Separate explicitly numbered option rows from uninterrupted passage paragraphs."""
    rows, blocks, lines = [], [], []
    in_table = False
    raw_lines = text.splitlines() + ['']
    for index, line in enumerate(raw_lines):
        if re.search(r'参考答案|答案解析|答案汇总|【答案】|^\s*答案\s*[:：]|\b(?:answer key|correct answers?)\b', line, re.I):
            if lines:
                blocks.append(' '.join(lines))
            break
        row = ROW.match(line)
        if row:
            in_table = True
            option_text = line[row.end():]
            if LABEL.findall(option_text) == ['A', 'B']:
                continuation = raw_lines[index + 1].lstrip()
                if re.match(r'C\s*[.．、]', continuation) and LABEL.findall(continuation) == ['C', 'D']:
                    option_text += ' ' + continuation
            options = _options(option_text)
            if options:
                rows.append((row[1], options))
        # Do not join a different exercise, an option column or handwritten Chinese notes to the passage.
        line = re.sub(r'[（(][\u3400-\u9fff]{1,12}[)）]', '', line)
        if '完形填空' in line:
            in_table = False
            lines.clear()
        if in_table or LABEL.search(line) or not line.strip() or re.search(r'[\u3400-\u9fff]', line):
            if lines:
                blocks.append(' '.join(lines))
                lines.clear()
        else:
            lines.append(line.strip())
    return rows, blocks


def _mixed_numbers(block, wanted):
    # When two printed columns were interleaved by OCR, individually legible
    # numbers can surround words from the other article. Do not adjudicate
    # from a block whose question sequence runs backwards or repeats.
    first, last = min(map(int, wanted)) - 14, max(map(int, wanted)) + 14
    numbers = [int(m[1]) for m in NUMBER.finditer(block) if first <= int(m[1]) <= last
               and not re.match(r'(?:[,.:]\d|-year|s\b|st\b|nd\b|rd\b|th\b|\s+(?:countries|years|months|people|hours)\b)',
                                block[m.end():], re.I)]
    return len(set(numbers)) >= 4 and any(b <= a for a, b in zip(numbers, numbers[1:]))


def _excerpts(block, wanted):
    marks = list(NUMBER.finditer(block))
    for i, mark in enumerate(marks):
        n = mark[1]
        if n not in wanted:
            continue
        # Confirm that this is one of a running sequence of printed blank numbers, not a quantity in prose.
        neighbours = (j for j in (i-1, i+1) if 0 <= j < len(marks))
        if not any(int(marks[j][1]) - int(n) == j - i and 8 < abs(marks[j].start() - mark.start()) < 500
                   for j in neighbours):
            continue
        left, right = block[:mark.start()], block[mark.end():]
        left_sentences = re.split(r'(?<=[.!?])\s+', left)
        right_sentences = re.split(r'(?<=[.!?])\s+', right)
        stem = (left_sentences[-1].rstrip(' _') + ' ____ ' + right_sentences[0].lstrip(' _')).strip()
        if len(re.findall(WORD, stem)) < 6 or len(stem) > 440:
            continue
        passage = ' '.join(left_sentences[-2:-1] + [stem] + right_sentences[1:2]).strip()
        if not (len(re.findall(WORD, passage)) >= 14 and len(passage) <= 1100):
            continue
        if re.search(r'[a-z]\s+(?:[A-Z][a-z]+ing|However|When|While|These|Those|The|Our|We|They)\s', passage):
            continue  # An unrelated column can interrupt a sentence at a line break.
        if re.search(r'_{2,}', left_sentences[-1].rstrip('_ ') + right_sentences[0].lstrip('_ ')):
            continue
        yield n, (stem, passage)


def _context(values):
    """Independent readings must agree on the words nearest both sides of the blank."""
    if not values:
        return None
    # The cleaner OCR is appended after the original. Sentence punctuation and
    # page breaks may differ, but a word shared somewhere in the page is insufficient.
    def edges(stem):
        left, right = stem.split('____', 1)
        return (re.findall(WORD, left.lower())[-5:], re.findall(WORD, right.lower())[:5])
    chosen = values[-1]
    for other in values[:-1]:
        for side, (a, b) in enumerate(zip(edges(chosen[0]), edges(other[0]))):
            if bool(a) != bool(b):
                return None
            count = min(len(a), len(b))
            if not count:
                continue
            a, b = (a[-count:], b[-count:]) if side == 0 else (a[:count], b[:count])
            if (set(a) & {'not', 'no', 'never', 'without'}) != (set(b) & {'not', 'no', 'never', 'without'}):
                return None
            if SequenceMatcher(None, ''.join(a), ''.join(b)).ratio() < 0.84:
                return None
    return chosen


def cloze_items(payload, task, numbers, *, search_candidates=True):
    """{number: {passage, stem, options}} using the selected photos only; skip incomplete blanks."""
    if task.get('type') != '完形填空' or not task.get('images'):
        return {}
    if isinstance(numbers, (int, str)):
        numbers = [numbers]
    wanted = {str(n) for n in numbers or () if str(n).isdigit()}
    if not wanted:
        return {}
    selected = set(task['images'])
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in selected]
    verified = {}
    if len(photos) == len(selected) == 1:
        sheet = printed_page(photos[0])
        if sheet:
            verified = checked_items(sheet, wanted)
            wanted = wanted - verified.keys()
            if not wanted:
                return verified
    options = {n: [] for n in wanted}
    contexts = {n: [] for n in wanted}
    for image in sorted(selected):
        pages = [_page(t) for t in dict.fromkeys(task_pages(payload, dict(task, images=[image])))]
        mixed = any(_mixed_numbers(block, wanted) for _, blocks in pages for block in blocks)
        for rows, blocks in pages:
            for n, bank in rows:
                if n in wanted:
                    options[n].append(bank)
            if not mixed:
                for block in blocks:
                    for n, excerpt in _excerpts(block, wanted):
                        contexts[n].append(excerpt)
    images = {p['id']: p.get('image_number') for p in payload.get('image_catalog') or [] if p.get('id') is not None}
    located = {}
    for record in (payload.get('grading') or {}).get('images') or []:
        if record.get('status') != 'GRADED' or images.get(record.get('message_id'), record.get('image')) not in selected:
            continue
        materials = [m for m in record.get('materials') or [] if m.get('type') == '完形填空']
        if len(materials) != 1:
            continue
        for item in materials[0].get('items') or []:
            n = str(item.get('number'))
            if n not in wanted or not item.get('located') or not item.get('before') or not item.get('after'):
                continue
            bank = _options(item.get('options') or '')
            if bank:
                options[n].append(bank)
                stem = f"{item['before']} ____ {item['after']}"
                located.setdefault(n, []).append((stem, stem))
    result = {}
    for n in wanted:
        visual = (task.get('items') or {}).get(n) or {}
        bank = _options(visual.get('options') or '')
        if bank:
            options[n].append(bank)
        banks = {tuple((k, v.lower()) for k, v in candidate.items()) for candidate in options[n]}
        exact = options[n][-1] if len(banks) == 1 else None
        if not exact:
            continue
        stem = visual.get('stem', '')
        visual_context = [(stem, stem)] if bank and stem.count('____') == 1 and len(re.findall(WORD, stem)) >= 12 else []
        evidence = (located.get(n) or []) + visual_context + contexts[n]
        excerpt = _context(evidence)
        if excerpt and len(re.findall(WORD, excerpt[1])) < 10:
            excerpt = None
        if excerpt:
            result[n] = dict(passage=excerpt[1], stem=excerpt[0], options=exact)
    fallback = _matched_candidates(payload, task, wanted - result.keys()) if search_candidates else {}
    for n, item in fallback.items():
        if all(bank == item['options'] for bank in options[n]):
            result[n] = item
    return {**result, **verified}

def _numbered_candidate(candidate):
    questions = candidate.get('questions') or []
    numbers = [str(q.get('number') or '') for q in questions]
    if len(numbers) < 3 or not all(n.isdigit() for n in numbers):
        return {}
    if [int(n) for n in numbers] != list(range(int(numbers[0]), int(numbers[0]) + len(numbers))):
        return {}
    passage = candidate.get('passage') or ''
    if re.search(r'答案|解析|answer key|correct answer', passage, re.I) or any(q.get('stem') for q in questions):
        return {}
    # Both forward and reverse scans must assign the printed number to this same
    # position. This excludes quantities in the story (e.g. "almost 12 years ago").
    marks = list(NUMBER.finditer(passage))
    def assign(sequence, matches):
        positions = {}
        iterator = iter(matches)
        for number in sequence:
            mark = next((m for m in iterator if m[1] == number), None)
            if mark is None:
                return {}
            positions[number] = mark
        return positions
    forwards = assign(numbers, marks)
    backwards = assign(reversed(numbers), reversed(marks))
    if not forwards or not backwards:
        return {}
    found = {}
    for n, q in zip(numbers, questions):
        mark = forwards[n]
        bank = _options(q.get('options') or {})
        if mark.start() != backwards[n].start() or not bank:
            continue
        left = re.split(r'(?<=[.!?])\s+', passage[:mark.start()])
        right = re.split(r'(?<=[.!?])\s+', passage[mark.end():])
        stem = left[-1].rstrip() + ' ____ ' + right[0].lstrip()
        found[n] = dict(stem=stem.strip(), passage=' '.join(left[-2:-1] + [stem] + right[1:2]).strip(), options=bank)
    return found if len(found) == len(numbers) else {}


def _table_rows(rows, numbers):
    """Independent row/column coordinates from printed option labels on this photo."""
    import statistics
    title = [b for b, t, _ in rows if '完形填空' in t]
    if len(title) != 1:
        return None
    boxes = [(b, t) for b, t, s in rows if b[1] > title[0][3] and s >= 0.65]
    centres = {}
    for label in 'BCD':
        found = [(b[0], (b[1] + b[3]) / 2) for b, t in boxes if re.match(r'^' + label + r'\s*[.．、]', t)]
        centres[label] = sorted(found, key=lambda p: p[1])
    if len(centres['B']) != len(numbers) or len(centres['D']) != len(numbers) or len(centres['C']) < 3:
        return None
    baseline = centres['B']
    steps = [b[1] - a[1] for a, b in zip(baseline, baseline[1:])]
    step = statistics.median(steps)
    if step <= 0 or any(not 0.7 * step < s < 1.4 * step for s in steps):
        return None
    anchors = [(m[1], b[0], (b[1]+b[3])/2) for b, t in boxes if (m := re.match(r'^(\d{1,3})\s*[.．、]?\s*A\s*[.．、]', t))]
    anchors.sort(key=lambda a:a[2])
    if len(anchors) < 3 or anchors[0][0] != numbers[0]:
        return None
    offset = baseline[0][1] - anchors[0][2]
    if abs(offset) > step:
        return None
    exact = 0
    for n, x, y in anchors:
        i = min(range(len(numbers)), key=lambda j:abs(baseline[j][1] - y - offset))
        if abs(baseline[i][1] - y - offset) >= 0.5 * step:
            return None
        if n == numbers[i]:
            exact += 1
        elif not (x == 0 and numbers[i].endswith(n)):
            return None
    if exact < 3:
        return None
    xs = [statistics.median(v[1] for v in anchors)] + [statistics.median(v[0] for v in centres[k]) for k in 'BCD']
    widths = [b - a for a, b in zip(xs, xs[1:])]
    if min(widths) <= 0 or min(widths) < 0.55 * max(widths):
        return None
    top = min(anchors[0][2],baseline[0][1]) - step
    return title[0][3], top, centres, xs, step


def _paired_option_row(rows, number):
    """Two lines per blank: bracket this A/C pair by question numbers, locate B/D from its neighbour."""
    anchors = [(int(m[1]), box) for box, text, _ in rows
               if (m := re.match(r'^\s*(\d{1,3})\s*[.．、]\s*A\s*[.．、]', text))]
    current = [b for n, b in anchors if n == number]
    following = [b for n, b in anchors if n == number+1]
    if len(current) != 1 or len(following) != 1:
        return {}
    top, bottom = current[0][1], following[0][1]
    step = bottom-top
    if step <= current[0][3]-top:
        return {}
    def band(start):
        return [(box, text) for box, text, _ in rows
                if start <= (box[1]+box[3])/2 < start+step]
    neighbour = band(bottom)
    labels = [[box for box, text in neighbour if re.match(k+r'\s*[.．、]\s*[a-z]', text)]
              for k in 'BD']
    if any(len(v) != 1 for v in labels):
        return {}
    b, d = (v[0] for v in labels)
    centre = lambda box: (box[1]+box[3])/2
    dy = centre(d)-centre(b)
    if dy <= 0 or abs(b[0]-d[0]) >= d[3]-d[1] or b[0] <= current[0][2]:
        return {}
    result = {}
    for box, text in band(top):
        left = box[0] < b[0]-(b[3]-b[1])
        text = re.split(r'[\u4e00-\u9fff]', text, maxsplit=1)[0].strip()
        if left:
            match = re.fullmatch(r'(?:\d+\s*[.．、]\s*)?([AC])\s*[.．、]\s*([a-z]+(?:[-\x27’ ][a-z]+)*)', text)
            if not match:
                continue
            letter, word = match.groups()
            ref = b if letter == 'A' else d
            if abs(centre(box)-(centre(ref)-step)) >= dy/2:
                return {}
        else:
            match = re.fullmatch(r'(?:([BD])\s*[.．、]\s*)?([a-z]+(?:[-\x27’ ][a-z]+)*)', text)
            if not match:
                continue
            word = match[2]
            centres = {k: centre(ref)-step for k, ref in zip('BD', (b,d))}
            letter = min(centres, key=lambda k: abs(centres[k]-centre(box)))
            if abs(centres[letter]-centre(box)) >= dy/2 or (match[1] and match[1] != letter):
                return {}
        if letter in result:
            return {}
        result[letter] = word
    return {k: result[k] for k in 'ABCD'} if set(result) == set('ABCD') else {}


@lru_cache(maxsize=16)
def _tight_rows(path, size, modified):
    from PIL import Image, ImageOps
    from . import images
    with Image.open(path) as source:
        page = images.upright(ImageOps.exif_transpose(source).convert('RGB'))
    page.thumbnail((2200, 2200))
    return images.ocr(page, upright=True, tight_lines=True)


def paired_options(photos, wanted):
    from pathlib import Path
    collected = {}
    for photo in photos:
        text = photo.get('text') or ''
        scope = [int(n) for n in wanted if re.search(rf'(?<!\d){n}\s*[.．、]\s*A\s*[.．、]', text)
                 and re.search(rf'(?<!\d){int(n)+1}\s*[.．、]\s*A\b', text)]
        if not scope or not photo.get('image_path'):
            continue
        try:
            path = Path(photo['image_path'])
            stat = path.stat()
            rows = _tight_rows(str(path), stat.st_size, stat.st_mtime_ns)
        except (OSError, ValueError, RuntimeError) as error:
            import logging
            logging.getLogger('autopilot').warning('完形选项局部重读失败，保留已有选项（图片 %s）：%s', photo.get('id'), error)
            continue
        for n in scope:
            values = _paired_option_row(rows, n)
            if values:
                collected.setdefault(str(n), []).append(values)
    return {n: banks[0] for n, banks in collected.items() if all(b == banks[0] for b in banks)}


def _same_cell(text, value, letter):
    label = list(LABEL.finditer(text))
    if label and (len(label) != 1 or label[0][1] != letter):
        return False
    if label:
        text = text[label[0].end():]
    else:
        text = re.sub(r'^[ .．、,，()0-9A-D]{0,7}(?=[a-z])', '', text)
    return re.findall(WORD, text.lower()) == re.findall(WORD, value.lower())


def _matches_row(rows, layout, index, bank):
    _, _, centres, xs, step = layout
    bx, by = centres['B'][index]
    dx, dy = centres['D'][index]
    if dx <= bx:
        return False
    slope = (dy - by) / (dx - bx)
    if abs(slope) * (dx - bx) > 1.8 * step:
        return False
    cells = [set() for _ in 'ABCD']
    for box, text, confidence in rows:
        x, y = box[0], (box[1] + box[3])/2
        col = min(range(4), key=lambda j:abs(x - xs[j]))
        if confidence < 0.65 or abs(x - xs[col]) > 0.45 * (xs[3] - xs[0]) / 3:
            continue
        if abs(y - (by + slope * (x - bx))) > 0.48 * step:
            continue
        for k, value in bank.items():
            if _same_cell(text, value, 'ABCD'[col]):
                cells[col].add(k)
    return all(values == {expected} for values, expected in zip(cells, 'ABCD'))


def _physical_blank(rows, layout, n, stem, page=None):
    lower, upper = layout[:2]
    spots = [b for b,t,s in rows if lower < b[1] < upper and t.strip() == n and s >= 0.8]
    if len(spots) != 1:
        return False
    x, y, right, bottom = spots[0]
    height = bottom-y
    left_text, right_text = stem.lower().split('____')
    normalize = lambda s: ''.join(re.findall('[a-z]+',s.lower()))
    edges = [normalize(left_text)[-24:], normalize(right_text)[:24]]
    observed, supported, strong = set(), set(), set()
    for b,t,s in rows:
        if s < 0.72 or not lower < b[1] < upper or abs((b[1]+b[3]-y-bottom)/2) > height*1.15:
            continue
        if 0 <= x - b[2] <= 4 * height:
            side, a, e = 0, normalize(t)[::-1], edges[0][::-1]
        elif 0 <= b[0] - right <= 4 * height:
            side, a, e = 1, normalize(t), edges[1]
        else:
            continue
        length = min(18, len(a), len(e))
        if length < 5:
            if min(len(a), len(e)) >= 2 and max(len(a), len(e)) <= 4:
                observed.add(side)
                if a == e:
                    supported.add(side)
            continue
        observed.add(side)
        if a[:length] == e[:length] or (length >= 9 and SequenceMatcher(None, a[:length], e[:length]).ratio() >= 0.83):
            supported.add(side)
            if length >= 9:
                strong.add(side)
    if supported != observed:
        return False
    if strong or page is None:
        return bool(strong)
    # A faint line may disappear in whole-photo OCR even though the printed
    # blank number survives. Read only the adjacent strip on the same baseline.
    from .vision import ocr
    for side, edge in enumerate(edges):
        if len(edge) < 14:
            continue
        low, high = (max(0, x - 18 * height), x) if side == 0 else (right, min(page.width, right + 18 * height))
        top = max(0, y - height // 2)
        cut = page.crop((low, top, high, min(page.height, bottom + height * 5 // 4)))
        if cut.width < 4 * height:
            continue
        for box, text, confidence in ocr(cut.resize((cut.width*2, cut.height*2)), upright=True):
            cy = top + (box[1] + box[3])/4
            gap = (high-low) - box[2]/2 if side == 0 else box[0]/2
            piece = normalize(text)
            if confidence < 0.9 or abs(cy-(y+bottom)/2) > height*0.5 or gap > height*3:
                continue
            if (piece[-14:] == edge[-14:] if side == 0 else piece[:14] == edge[:14]):
                return True
    return False


def _matched_candidates(payload, task, wanted):
    """Use a search candidate only after this paper independently identifies EACH blank and all four choices."""
    if not wanted:
        return {}
    from pathlib import Path
    pictures = {p.get('image_number'): p.get('image_path') for p in payload.get('image_catalog') or []}
    results = {}
    from .search import candidates_for
    for record in (payload.get('search_result') or {}).get('images') or []:
        image = record.get('image')
        path = pictures.get(image)
        if image not in task['images'] or not path:
            continue
        candidates = [_numbered_candidate(c) for c in candidates_for(record, task)]
        candidates = [c for c in candidates if wanted.intersection(c)]
        if not candidates:
            continue
        try:
            stat = Path(path).stat()
            rows, page = _paper_rows(str(path), stat.st_size, stat.st_mtime_ns, record.get('image_sha256'))
        except (OSError, ValueError, RuntimeError, ImportError):
            continue
        for candidate in candidates:
            numbers = list(candidate)
            layout = _table_rows(rows, numbers)
            if not layout:
                continue
            located = {n for n in numbers if _physical_blank(rows, layout, n, candidate[n]['stem'])}
            if len(located) < 3:
                continue
            for i, n in enumerate(numbers):
                item = candidate[n]
                if n not in wanted or not _matches_row(rows, layout, i, item['options']):
                    continue
                try:
                    anchored = n in located or _physical_blank(rows, layout, n, item['stem'], page)
                except (OSError, RuntimeError, ValueError, ImportError):
                    anchored = False
                if anchored:
                    results.setdefault(n, []).append(item)
    return {n: items[0] for n, items in results.items() if all(item == items[0] for item in items[1:])}


@lru_cache(maxsize=3)
def _paper_rows(path, size, modified, digest):
    from PIL import Image
    from hashlib import sha256
    from .images import upright
    from .vision import ocr
    with open(path, 'rb') as source:
        if digest and sha256(source.read()).hexdigest() != digest:
            return [], None
        source.seek(0)
        with Image.open(source) as original:
            page = upright(original.convert('RGB'))
    page.thumbnail((2200, 2200))
    return ocr(page, upright=True), page.convert('L')
