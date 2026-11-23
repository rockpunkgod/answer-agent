"""Read printed insertion exercises from the original photo with local OCR."""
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
