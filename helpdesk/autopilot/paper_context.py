"""Recover reading passages and sentence insertion exercises from the student's printed paper."""
from functools import lru_cache
from difflib import SequenceMatcher
from pathlib import Path
import re
from statistics import median

from PIL import Image, ImageOps

from . import images


_LABEL = re.compile(r"^([A-G])(?:[.．、]\s*|\s+)(?=[A-Z])")
_END = re.compile(r"[.!?][\"”']?$")
_START = re.compile(r"^[A-Z][A-Za-z'’-]+\b")


def _lines(page):
    rows = [(box, text.strip(), score) for box, text, score in images.ocr(page, upright=True)
            if score >= .70 and text.strip()]
    return rows, images._line_rows(rows)


def _panel(page, box):
    panel = page.crop(box)
    rows, _ = _lines(panel)
    return images._line_rows([(b,t,s) for b,t,s in rows
                              if not (len(t) <= 4 and not re.search(r'\d|[.!?]',t)
                                      and (b[0] < panel.width*.07 or b[2] > panel.width*.96))])


def _options(lines, witness=None, corroborate=False):
    """A–G, including obscured labels only when all seven regular rows are present."""
    for first, (_, text) in enumerate(lines):
        if not (re.match(r'^A[.．、]\s*[A-Z]', text) or (corroborate and re.match(r'^A[A-Z][a-z]', text))):
            continue
        noise = r'\d{1,2}|[b-h]' if corroborate else r'\d{1,2}'
        tail = [(y,t) for y,t in lines[first:] if not re.fullmatch(noise, t)]
        options, starts, counts, explicit = {}, [], [], 0
        position = 0
        for letter in 'ABCDEFG':
            if position >= len(tail):
                break
            y, line = tail[position]
            label = _LABEL.match(line) or re.match(r'^([A-G])(?=[A-Z][a-z])', line)
            if label and label[1] != letter:
                break
            if label:
                line = line[label.end():]
                explicit += 1
            else:
                line = re.sub(r'^(?:[.．、]|\d[.．]?)\s+(?=[A-Z])', '', line)
            if not (_START.match(line) or (corroborate and re.match(r"^[AI]\s+[A-Za-z]", line))):
                break
            starts.append(y)
            parts = [line]
            position += 1
            while not _END.search(parts[-1]) and position < len(tail) and len(parts) < 4:
                following = tail[position][1]
                if _LABEL.match(following) or re.search(r'[\u4e00-\u9fff]', following):
                    break
                parts.append(following)
                position += 1
            sentence = ' '.join(parts)
            if not _END.search(sentence) or not 3 <= len(sentence.split()) <= 55 or re.search(r'[\u4e00-\u9fff]', sentence):
                break
            options[letter] = sentence
            counts.append(len(parts))
        if len(options) != 7:
            continue
        steps = [b - a for a, b in zip(starts, starts[1:])]
        step = median(steps)
        # If even one option is split in two or an entire line is dropped, it
        # must not shift subsequent letters. Demand a complete, regular seven-row
        # layout when the print/pen obscures more than one literal label.
        if explicit < 6 and (explicit < (2 if witness else 3) or len(set(counts)) != 1 or min(steps) < .78*step or max(steps) > 1.22*step):
            continue
        if position < len(tail) and tail[position][0]-starts[-1] < step*1.4 and _START.match(tail[position][1]):
            continue
        if witness and any(SequenceMatcher(None, witness[k].lower(), v.lower()).ratio() < .92 for k,v in options.items()):
            continue
        return first, options
    return None


def _exercise(lines, bank, left=()):
    if not bank:
        return ''
    start, options = bank
    passage = [line for _, line in [*left, *lines[:start]]]
    instruction = [i for i, line in enumerate(passage) if re.search(r'七选五|选项中有两项为多余选项', line)]
    if instruction:
        passage = passage[instruction[-1]+1:]
    elif not re.match(r'^(?:[A-G][.\s]*)?\d{1,2}[.\s_]+[A-Z]', ' '.join(passage)):
        return ''
    clean = []
    for line in passage:
        if re.fullmatch(r'[\s\d.,+−=×]*(?:sin|cos|tan|in)\s*\d[\s\d.,+−=×]*', line, re.I):
            continue
        line = re.sub(r'\b(\d{1,2})\s+[A-G]{1,2}(?=\s+[A-Z]|\s*$)', r'\1', line)
        line = re.sub(r'(?<!\d)(\d{1,2})(?=[A-Za-z]{3,}\b)', r'\1 ', line)
        line = re.sub(r'(?<=[.!?])\s+(?:[A-G]{1,2}|\d{1,2}[-–]\d{1,2}(?:\s+\w+){1,3})\s*$', '', line)
        if re.fullmatch(r'(?:[A-G]{1,2}|\d{1,2}\s*[-–]\s*\d{1,2}|\d+\s*min)', line, re.I):
            continue
        clean.append(line)
    return '\n'.join(['七选五', *clean, *(f'{k}. {v}' for k,v in options.items())])


@lru_cache(maxsize=48)
def _read(path, changed, size):
    with Image.open(path) as source:
        page = images.upright(ImageOps.exif_transpose(source).convert('RGB'))
    page.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
    _, full = _lines(page)
    column = None
    w, h = page.size
    # Text from two print columns can appear in a single OCR line. Read the
    # right region on its own and locate the gutter from the aligned starts of
    # its long lines. Narrow fragments at the adjacent page edge are excluded.
    edge = int(.445*w)
    right_rows, _ = _lines(page.crop((edge, 0, w, h)))
    anchors = [b[0]+edge for b, t, _ in right_rows if len(t) >= 30 and .455*w <= b[0]+edge <= .59*w]
    if len(anchors) >= 6:
        bands = [[x for x in anchors if pos <= x < pos+.02*w] for pos in range(int(.455*w), int(.59*w), max(1,int(.01*w)))]
        count = max(map(len, bands))
        aligned = next((v for v in bands if len(v) >= max(5, count*.55)), [])
        if aligned:
            gutter = int(median(aligned) - .007*w)
            right_rows = [(b,t,s) for b,t,s in right_rows if b[2]+edge >= gutter+.045*w
                          and gutter-.012*w <= b[0]+edge < gutter+.86*(w-gutter)]
            right = images._line_rows(right_rows)
            bank = _options(right)
            # Only the cross-checked path may use an obscured first label or
            # discard a stray pencil letter. It must corroborate every option.
            column_bank = _options(right, corroborate=True)
            if column_bank:
                column = ('\n'.join(t for _, t in right[:column_bank[0]]), column_bank[1])
            if bank:
                ends = [b[2]+edge for b,t,s in right_rows if len(t) >= 35 and b[2]+edge > w*.78]
                printed_top = [y for y,line in full if re.search(r'第二节|七选五|选项中有两项为多余选项', line)]
                y0 = max(0, int(min(printed_top)-.03*h)) if printed_top else 0
                if ends:
                    far = min(w, int(median(ends) + .025*w))
                    narrow = _panel(page, (max(0,gutter-int(.004*w)), y0, far, h))
                    tight_bank = _options(narrow, bank[1])
                    if tight_bank:
                        right, bank = narrow, tight_bank
                    else:
                        first = next((i for i,(_,t) in enumerate(narrow) if re.match(r'^A[.．、]\s*[A-Z]', t)), None)
                        if first is not None:
                            right, bank = narrow, (first, bank[1])
                left = _panel(page, (0, y0, min(w,gutter+int(.017*w)), h))
                right_page = _exercise(right, bank, left)
                if right_page:
                    return right_page, column
    return _exercise(full, _options(full)), column


def gap_observations(path):
    if not path:
        return '', None
    try:
        path = Path(path)
        stat = path.stat()
        return _read(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError, RuntimeError):
        return '', None


def gap_page(path):
    return gap_observations(path)[0]


@lru_cache(maxsize=24)
def _split_gap_panel(path, modified, size, first_option):
    with Image.open(path) as original:
        page = images.upright(ImageOps.exif_transpose(original).convert('RGB'))
    page.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
    rows = images.ocr(page, upright=True)
    def words(text):
        return re.findall('[a-z]+', text.casefold())
    labels = [box for box, text, _ in rows if words(text) == ['a', *words(first_option)]]
    if len(labels) != 1:
        return ''
    label = labels[0]
    headings = [box for box, text, _ in rows if box[3] <= label[1] and
                re.search(r'七选五|选项中有两项为多余选项|第二节\s*[（(]\s*共\s*5\s*小题', text)]
    if not headings:
        return ''
    heading = max(headings, key=lambda b: b[1])
    left, right = 0, page.width
    gutter = _reading_gutter(rows, page.width)
    if gutter is not None:
        if max(heading[2], label[2]) <= gutter:
            right = gutter
        elif min(heading[0], label[0]) >= gutter:
            left = gutter
        else:
            return ''
    panel = page.crop((left, heading[3], right, label[1]))
    lines = images._line_rows([(b, t, s) for b, t, s in images.ocr(panel, upright=True, tight_lines=True)
                               if _ENG.search(t) or t.strip().isdigit()])
    return '\n'.join(t for _, t in lines)


def split_gap_passage(photo, first_option):
    if not photo.get('image_path'):
        return ''
    try:
        path = Path(photo['image_path'])
        stat = path.stat()
        return _split_gap_panel(str(path), stat.st_mtime_ns, stat.st_size, first_option)
    except (OSError, ValueError, RuntimeError) as error:
        import logging
        logging.getLogger('autopilot').warning('七选五原图局部重读失败，保留原题面（图片 %s）：%s', photo.get('id'), error)
        return ''

# Reading passages -----------------------------------------------------------

_STEM = re.compile(r"^(?:(?:[A-D]\s*)?[(（]?(\d{1,2})[)）.．、\s]+)?(What|Which|Why|How|Who|Where|When|According|Based|In paragraph|The underlined)\b", re.I)
_CHOICE = re.compile(r"^\s*(?:[A-D][.．、](?=\s*[A-Za-z])|[A-D]\s+(?=[A-Z][a-z]))")
_ENG = re.compile(r"[A-Za-z]{2,}")


def _reading_gutter(rows, width):
    standard = images._gutter(rows, 0, width)
    if standard is not None:
        return standard
    # A few lines can run together across a narrow gutter. Lines ending just
    # to its left and starting just to its right still identify both margins.
    spans = [(b[0], b[2]) for b, text, score in rows if score >= .65
             and len(_ENG.findall(text)) >= 3 and b[2] - b[0] >= .21 * width]
    best = None
    for x in range(int(.32 * width), int(.71 * width), max(1, int(.005 * width))):
        left = [b for a, b in spans if x - .024 * width <= b <= x]
        right = [a for a, b in spans if x <= a <= x + .024 * width]
        if min(len(left), len(right)) < 4:
            continue
        bridges = sum(a < x - .08 * width and b > x + .08 * width for a, b in spans)
        if bridges >= min(len(left), len(right)) * 2:
            continue
        merit = (min(len(left), len(right)), len(left) + len(right), -bridges)
        if best is None or merit > best[0]:
            best = merit, int((median(left) + median(right)) / 2)
    return best[1] if best else None


def _reading_rows(rows, width):
    # Keep the widest print area in this column. Thin slivers from another page
    # at a photographed edge do not belong before each line of this passage.
    anchors = [(b[0], b[2]) for b, t, s in rows if s >= .63 and b[2]-b[0] > width * .41
               and len(_ENG.findall(t)) >= 4]
    if len(anchors) < 4:
        return []
    left = median(a for a, _ in anchors)
    right = median(b for _, b in anchors)
    chosen = [(b, t) for b, t, s in rows if s >= .55 and left - .23 * width < (b[0]+b[2])/2 <= right + .05 * width
              and (b[2] >= left + .04 * width or re.search(r'\d{1,2}', t))]
    chosen.sort(key=lambda r: ((r[0][1] + r[0][3]) / 2, r[0][0]))
    lines = []
    for box, text in chosen:
        y = (box[1] + box[3])/2
        if lines and abs(y - lines[-1][0]) <= (box[3] - box[1]) * .46:
            lines[-1][1].append((box[0], box[2], text.strip()))
        else:
            lines.append((y, [(box[0], box[2], text.strip())]))
    result = []
    for y, frags in lines:
        parts = sorted(frags)
        # A nearby page can share the baseline. Remove a marginal fragment only
        # where its gap from the primary print accounts for >10% of the column.
        while len(parts) > 1 and parts[0][1] < left and parts[1][0]-parts[0][1] > width*.1:
            parts.pop(0)
        while len(parts) > 1 and parts[-1][0] > right and parts[-1][0]-parts[-2][1] > width*.1:
            parts.pop()
        result.append((y, parts[0][0], parts[-1][1], ' '.join(t for _,_,t in parts)))
    return result


def _reading_lines(rows, width):
    lines = _reading_rows(rows, width)
    if not lines:
        return []
    # Indents are relative to the local, slanting print margin. A neighbour
    # can itself be indented, so use the lower quarter of nearby long starts.
    out = []
    for i, (y, x, end, text) in enumerate(lines):
        neighbours = [(yy, xx) for yy, xx, last, line in lines[max(0,i-6):i+7]
                      if yy != y and last-xx >= width * .48 and len(_ENG.findall(line)) >= 4]
        slopes = [(b-a)/(yb-ya) for (ya,a),(yb,b) in zip(neighbours,neighbours[1:])
                  if yb > ya and abs(b-a) <= width*.035]
        slope = median(slopes) if slopes else 0
        starts = sorted(xx + slope*(y-yy) for yy,xx in neighbours)
        indent = bool(len(starts) >= 3 and x-starts[len(starts)//4] > width*.040)
        out.append((text, indent))
    return out


def _join_reading_tiles(left, right):
    """Rejoin overlapping English print using consecutive shared words."""
    pattern = r"[A-Za-z0-9]+(?:['’][A-Za-z]+)?"
    a = list(re.finditer(pattern, left))
    b = list(re.finditer(pattern, right))
    words = lambda seq: [m[0].casefold().replace('’', "'") for m in seq]
    part = SequenceMatcher(None, words(a[-13:]), words(b[:13]), autojunk=False).find_longest_match()
    start = max(0, len(a)-13) + part.a
    if part.size < 2 or part.b > 3 or len(a) - (start + part.size) > 3:
        return ''
    return left[:a[start].start()] + right[b[part.b].start():]


def _restore_sparse_rows(page, rows):
    """Read missing horizontal bands in overlapping narrow views of the same line.

    RapidOCR can drop a faint, curved long line entirely even when each of its
    short runs is legible. Only use this recovery above the first printed stem
    and when there are real gaps between detected lines.
    """
    width, height = page.size
    numbered = [b[1] for b,t,s in rows if s >= .6 and (m := _STEM.match(t.strip())) and m[1]]
    if not numbered:
        return rows
    end = min(numbered)
    region = [(b,t,s) for b,t,s in rows if b[1] < end and s >= .65 and len(_ENG.findall(t)) >= 3]
    long = [b for b,t,s in region if b[2]-b[0] > .44*width]
    if len(long) < 4:
        return rows
    xs = sorted(b[0] for b in long)
    x0 = max(0, int(xs[len(xs)//5] - .045*width))
    x1 = min(width, int(median(b[2] for b in long) + .035*width))
    mids = sorted((b[1]+b[3])/2 for b,t,s in region)
    steps = [b-a for a,b in zip(mids,mids[1:]) if .009*height <= b-a <= .04*height]
    if len(steps) < 3:
        return rows
    step = median(steps)
    gaps = [(a,b) for a,b in zip([0,*mids], mids) if b-a > step*2.8]
    if not gaps or x1-x0 <= .45*width:
        return rows
    y0 = max(0, int(gaps[0][0]-step))
    y1 = min(end, int(gaps[-1][1]+step))
    span = x1-x0
    tile = int(.32 * span)
    starts = [int(x0+i*(span-tile)/4) for i in range(5)]
    anchors = []
    for i, x in enumerate(starts):
        patch = page.crop((x,y0,x+tile,y1))
        for b,t,confidence in images.ocr(patch, upright=True):
            y = y0+(b[1]+b[3])/2
            if confidence < .70 or len(_ENG.findall(t)) < 2 or not any(a+.44*step < y < z-.44*step for a,z in gaps):
                continue
            if i == 0:
                anchors.append(dict(y=y, first=(b[0]+x,y0+b[1]), last=(b[2]+x,y0+b[3]),
                                    text=t, tile=i))
                continue
            nearby = [a for a in anchors if a['tile'] == i-1 and abs(a['y']-y) < step*.68]
            for a in sorted(nearby, key=lambda a: abs(a['y']-y)):
                joined = _join_reading_tiles(a['text'], t)
                if joined:
                    a.update(y=y, last=(b[2]+x,y0+b[3]), text=joined, tile=i)
                    break
    recovered = []
    for a in anchors:
        if len(_ENG.findall(a['text'])) < 4:
            continue
        # A nonjoined line is a fragment. Do not turn it into a continuous quote.
        t = a['text']
        if a['tile'] < len(starts)-1 and not _END.search(t):
            t = re.sub(r"\s+\S+$", " […]", t)
        left, top = a['first']
        right, bottom = a['last']
        recovered.append(([left,top,right,max(top+3,bottom)], t, .75))
    return [*rows, *recovered]


@lru_cache(maxsize=20)
def _reading_photo(path, modified, size):
    with Image.open(path) as original:
        page = images.upright(ImageOps.exif_transpose(original).convert('RGB'))
    page.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
    rows = images.ocr(page, upright=True)
    width, height = page.size
    gutter = _reading_gutter(rows, width)
    if gutter is None:
        return [_reading_lines(_restore_sparse_rows(page, rows), width)]
    columns = []
    for lo, hi in ((0, gutter), (gutter, width)):
        column = page.crop((lo, 0, hi, height))
        columns.append(_reading_lines(images.ocr(column, upright=True), hi-lo))
    return columns


def _reading_blocks(columns):
    """Separate prints by stand-alone section letters and runs of question stems."""
    sections = []
    body, questions, pending, in_questions = [], {}, None, False
    after_last_choice = False
    for column in columns:
        for i, (line, indent) in enumerate(column):
            text = line.strip()
            labels = re.findall(r'(?<![A-Za-z])([A-D])[.．、](?=\s*[A-Za-z])', text)
            if re.fullmatch(r'[A-D]\s*[*★☆]*', text):
                # A lone handwritten letter between a stem and its options
                # does not mark an article. A printed rating or following
                # prose distinguishes the start in a column that shows both.
                following = column[i+1][0] if i+1 < len(column) else ''
                if len(text) > 1 or (len(_ENG.findall(following)) >= 4
                                     and not _CHOICE.match(following) and not _STEM.match(following)):
                    if body or questions:
                        sections.append((body, questions))
                    body, questions, pending, in_questions, after_last_choice = [], {}, None, False, False
                continue
            # On a cropped page the next article's letter can be outside the
            # photo. An indented new sentence after option D, followed by
            # sustained prose on two further lines, gives a second boundary.
            if (after_last_choice and indent and re.match(r'["“‘\']?(?:[A-Z][a-z]|[AI]\s)', text)
                    and len(column[i:i+3]) == 3 and all(
                        len(_ENG.findall(s)) >= 4 and not _CHOICE.match(s) and not _STEM.match(s)
                        for s, _ in column[i:i+3])):
                if body or questions:
                    sections.append((body, questions))
                body, questions, pending, in_questions = [], {}, None, False
            after_last_choice = False
            if _CHOICE.match(text) and len(set(labels)) >= 2:
                in_questions, pending = True, None
                after_last_choice = 'D' in labels
                continue
            stem = _STEM.match(text)
            if stem and stem[1]:
                in_questions = True
                pending = stem[1]
                questions[pending] = text[stem.start(2):].split('?', 1)[0] + ('?' if '?' in text else '')
                continue
            if not in_questions and _CHOICE.match(text) and any(_CHOICE.match(s) for s, _ in column[i + 1:i + 5]):
                in_questions = True
                # A cropped question number/stem can disappear while its option
                # bank remains legible. Keep the preceding passage, drop the bank.
                if body and (body[-1].rstrip().endswith('?') or len(_ENG.findall(body[-1])) <= 2):
                    body.pop()
            if in_questions:
                if pending and '?' not in questions[pending] and not _CHOICE.match(text) and len(questions[pending]) < 140:
                    questions[pending] += ' ' + text
                if _CHOICE.match(text):
                    pending = None
                    after_last_choice = text.startswith('D')
                continue
            if re.search(r'共\s*\d+\s*小题|每小题', text):
                body.clear()
                continue
            if len(_ENG.findall(text)) >= 2 and not re.search(r'\d+\s*[—–-]+\s*\d+\s+[\u4e00-\u9fff]', text):
                if indent or not body:
                    body.append(text)
                else:
                    body[-1] += ' ' + text
    if body or questions:
        sections.append((body, questions))
    return sections


def _reading_material_words(text):
    return {s.lower() for s in re.findall(r'[A-Za-z]{4,}|\b(?:19|20)\d{2}\b', text)} - {
        'paragraph', 'question', 'reading', 'passage', 'text', 'article', 'what',
        'with', 'about', 'from', 'when', 'which', 'that', 'this', 'they', 'their',
        'does', 'have', 'underlined', 'words', 'following', 'according'}


def reading_passages(payload, task):
    """Printed passage fragments and associated English stems, confined to these photos."""
    if task.get('type') not in {'阅读理解', '客观题方法'}:
        return []
    numbers = set(task.get('images') or [])
    material = _reading_material_words(task.get('material') or '')
    names = set(re.findall(r'\b[A-Z][a-z]{3,}\b', task.get('material') or ''))
    from .segments import missing_targets
    targets = set(missing_targets(task.get('targets'), '') or re.findall(r'\d+', str(task.get('targets') or '')))
    if not numbers or not material:
        return []
    photos = [p for p in payload.get('image_catalog') or [] if p.get('image_number') in numbers]
    from .semantic_review import reading_transcript
    sheet = reading_transcript(photos, targets) if len(photos) == len(numbers) else None
    if sheet:
        paragraphs = sheet['paragraphs']
        stems = {n: item['stem'] for n, item in sheet['questions'].items()}
        passage = '\n'.join(paragraphs)
        if (not targets or targets.intersection(stems)) and len(
                material & _reading_material_words(passage + ' ' + ' '.join(stems.values()))) >= min(2, len(material)):
            return [dict(image_number=min(numbers), source_images=sorted(numbers), text=passage,
                         questions=stems, verified_paragraphs=True)]
    result = []
    for photo in photos:
        number = photo.get('image_number')
        if number not in numbers or not photo.get('image_path'):
            continue
        path = Path(photo['image_path'])
        try:
            stat = path.stat()
            cols = _reading_photo(str(path), stat.st_mtime_ns, stat.st_size)
        except (OSError, ValueError, RuntimeError):
            continue
        for section, (paragraphs, stems) in enumerate(_reading_blocks(cols)):
            passage = '\n'.join(paragraphs)
            if len(_ENG.findall(passage)) < 25:
                continue
            scoped = {n: stem for n, stem in stems.items() if not targets or n in targets}
            if stems and not scoped:
                continue
            overlap = material & _reading_material_words(passage + ' ' + ' '.join(scoped.values()))
            previous = result[-1] if result else None
            continuation = (section == 0 and scoped and previous and not previous['questions']
                            and previous['image_number'] == number-1 and any(
                                re.search(rf'\b{name}\b', passage) and re.search(rf'\b{name}\b', previous['text'])
                                for name in names))
            if len(overlap) < min(2, len(material)) and not continuation:
                continue
            block = dict(image_number=number, text=passage, questions=scoped)
            if scoped and result and not result[-1]['questions'] and result[-1]['image_number'] == number-1:
                previous = result[-1]
                # Two physically adjacent selected pages must both independently
                # match the material, and share one of its identifying words.
                words = _reading_material_words(previous['text']) & _reading_material_words(passage)
                if material & words:
                    block.update(text=previous['text'] + '\n' + passage, source_images=[number-1, number])
                    result.pop()
            result.append(block)
    # A material title or a stem can share common words with the other article
    # on the same page. Once the printed target was found, keep its passage and
    # any continuation already linked to it, dropping disconnected guesses.
    numbered = [block for block in result if block['questions']]
    return numbered if targets and numbered else result


def reading_context(payload, task):
    """First-answer context. Original line indentation can be incomplete after OCR."""
    blocks = reading_passages(payload, task)
    if not blocks:
        return ''
    parts = ['原卷阅读正文（按本题图片的印刷栏顺序，段首/页首可能残缺）。题干限定段落、人物、时间或研究范围时，先在原卷定位，再核对选项。'
             '直接引语连同署名一起读，保留比较、转折、先后、否定及可能性。段号只有在原图篇首和段界均清楚时才写；只看到片段时用原句定位。']
    for block in blocks:
        nums = '、'.join(block['questions'])
        source = '、'.join(map(str, block.get('source_images') or [block['image_number']]))
        title = f'图{source}' + (f'（可见印刷题号 {nums}）' if nums else '（正文片段）')
        passage = block['text']
        if block.get('verified_paragraphs'):
            passage = '\n'.join(f'第{i}段 {line}' for i, line in enumerate(passage.splitlines(), 1))
        parts.append(title + '\n' + passage)
    return '\n\n'.join(parts)

