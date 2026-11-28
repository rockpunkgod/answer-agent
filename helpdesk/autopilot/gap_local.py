"""Compare local image transcription with the printed number and its neighbouring words."""
import base64
from functools import lru_cache
import hashlib
from io import BytesIO
import json
import logging
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time

from .gap_context import _bank, _sections, _TOKEN
from .local_intent import api

WORDS = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?")
NUMBER = re.compile(r'(?<![\w./])(?:\[([1-9]\d?)\]|([1-9]\d?))(?=\s|[_＿]|$)')
PROMPT = (
    'Transcribe the photographed printed seven-choice exercise. Copy the ENTIRE English passage word for word '
    'IN PRINTED READING ORDER, paragraphs and subheadings included, retaining each of the five PRINTED blank '
    'numbers in its original position, wrapped in square brackets. If a blank is a heading at the start of a '
    'bullet, keep that bullet before the blank. Copy printed options A to G. Ignore any handwriting, annotations, '
    'marginal keys, earlier multiple-choice and later exercises. Do not fill blanks, reason, or say which options '
    'are correct. Never guess missing text; mark it [...].'
)


def words(text):
    return [m[0].casefold().replace('’', "'") for m in WORDS.finditer(text)]


def occurrences(text, phrase):
    return [i for i in range(len(text) - len(phrase) + 1) if text[i:i + len(phrase)] == phrase]


def ocr_anchor(number, photo_text, passage):
    """Recover a missing position using same-line words immediately following its number in original OCR."""
    corpus = list(WORDS.finditer(passage))
    text = words(passage)
    positions = set()
    pattern = re.compile(r'(?<![\dA-Za-z])' + str(number) + r'(?!\d)[ _＿.．、\]）)]*')
    for line in photo_text.splitlines():
        for match in pattern.finditer(line):
            tail = line[match.end():].lstrip()
            if not re.match('[A-Za-z]', tail):
                continue
            tokens = words(tail)
            for size in range(len(tokens), 3, -1):
                hits = occurrences(text, tokens[:size])
                if len(hits) == 1:
                    positions.add(corpus[hits[0]].start())
                    break
    if len(positions) == 1:
        return positions.pop()
    return None


def locate(transcript, photo_text, requested):
    passage = transcript['passage']
    bank = transcript['options']
    embedded = _bank(passage)
    mismatch = False
    if embedded:
        passage, printed = embedded
        mismatch = any(words(printed[k]) != words(bank.get(k, '')) for k in 'ABCDEFG')
        bank = printed
    elif re.search(r'(?m)^\s*A[.．、]\s+', passage):
        return dict(contexts={}, unlocated=list(requested), reason='转录含多题选项且未能确认七个印刷行')

    anchors = {}
    for number in requested:
        marked = list(re.finditer(r'(?<![\w./])\[' + str(number) + r'\](?!\w)', passage))
        matches = marked or [m for m in NUMBER.finditer(passage) if (m[1] or m[2]) == str(number)]
        if len(matches) == 1:
            anchors[number] = (*matches[0].span(), '整页转录含空号')
        elif not matches:
            offset = ocr_anchor(number, photo_text, passage)
            if offset is not None:
                anchors[number] = (offset, offset, '按原图OCR同号后的连续英文找回')

    numbers = sorted(anchors)
    if any(anchors[a][1] > anchors[b][0] for a, b in zip(numbers, numbers[1:])):
        return dict(contexts={}, unlocated=list(requested), reason='题号顺序与正文冲突')
    contexts = {}
    for i, number in enumerate(numbers):
        start, end, method = anchors[number]
        prev_end = anchors[numbers[i - 1]][1] if i else 0
        next_start = anchors[numbers[i + 1]][0] if i + 1 < len(numbers) else len(passage)
        left = passage[prev_end:start].strip().rstrip('•').strip()
        right = passage[end:next_start].strip()
        annotation = re.match(r'^([A-G])[ \t]*[.,，。:：][ \t]+(?=[A-Za-z])', right)
        contexts[str(number)] = dict(left=left[-380:], right=right[annotation.end() if annotation else 0:][:380],
                                     method=method, unattributed_letter_near_blank=annotation[1] if annotation else None)
    source = words(photo_text)
    supported = {k: bool(words(v) and occurrences(source, [k.lower(), *words(v)[:4]])) for k, v in bank.items()}
    return dict(contexts=contexts, unlocated=sorted(set(requested) - set(numbers)), options=bank,
                separate_option_field_disagrees=mismatch, ocr_label_and_opening=supported)



def transcribe(paths, originals, settings, oriented, deadline=None):
    if deadline is not None and deadline <= time.time():
        raise TimeoutError('看图时间已用完')
    if oriented:
        from .images import _load, upright
        originals = []
        for path in paths:
            buffer = BytesIO()
            upright(_load(path)).save(buffer, format='PNG')
            originals.append(buffer.getvalue())
    text_value = {'type': 'string'}
    bank = dict(type='object', properties={k: text_value for k in 'ABCDEFG'}, required=list('ABCDEFG'))
    schema = dict(type='object', properties=dict(passage=text_value, options=bank), required=['passage', 'options'])
    message = dict(role='user', content=PROMPT, images=[base64.b64encode(image).decode() for image in originals])
    data = dict(model=settings.local_model, stream=False, think=False, format=schema, keep_alive='60s',
                options=dict(temperature=0, num_ctx=8192, num_predict=2200), messages=[message])
    timeout = settings.local_model_timeout
    if deadline is not None:
        timeout = min(timeout, deadline - time.time())
        if timeout < 1:
            raise TimeoutError('看图时间已用完')
    value = api(settings, '/api/chat', data, timeout=timeout)
    if not value.get('done') or value.get('done_reason') == 'length':
        raise ValueError('本机卷面转录未完成')
    result = json.loads(value['message']['content'])
    if not isinstance(result, dict) or not isinstance(result.get('passage'), str) or not isinstance(result.get('options'), dict):
        raise ValueError('本机卷面转录格式不完整')
    if set(result['options']) != set('ABCDEFG') or not all(isinstance(v, str) for v in result['options'].values()):
        raise ValueError('本机选项转录格式不完整')
    return result

def _edge_words(reference, source, before):
    """Return only the literal span shared right beside the same photographed number."""
    matches = list(_TOKEN.finditer(reference))
    physical = [m[0].casefold() for m in _TOKEN.finditer(source)]
    ordered = reversed(matches) if before else iter(matches)
    paired = reversed(physical) if before else iter(physical)
    shared = []
    for word, seen in zip(ordered, paired):
        if word[0].casefold() != seen or not word[0].isascii() or not word[0].isalpha() or len(shared) >= 28:
            break
        shared.append(word)
    if len(shared) < 4:
        return ''
    return reference[min(m.start() for m in shared):max(m.end() for m in shared)]


@lru_cache(maxsize=24)
def _physical_text(path, size, modified):
    from . import images
    from .paper_context import _reading_gutter
    page = images.upright(images._load(path))
    page.thumbnail((2200, 2200))
    rows = images.ocr(page, upright=True, tight_lines=True)
    gutter = _reading_gutter(rows, page.width)
    if gutter is None:
        return '\n'.join(images._columns(rows, 0, page.width, 0))
    lines = []
    for left, right in ((0, gutter), (gutter, page.width)):
        column = page.crop((left, 0, right, page.height))
        rows = images.ocr(column, upright=True, tight_lines=True)
        lines.extend(images._columns(rows, 0, column.width, 0))
    return '\n'.join(lines)


def _at_number(number, context, text):
    hits = set()
    for mark in re.finditer(r'(?<!\d)(?<!\d\.)' + number + r'(?!\d)', text):
        start, end = mark.span()
        tail = re.sub(r'^[ _＿]*[A-G][ \t]*[.．、,，:：](?=\s)', '', text[end:end+500])
        before = _edge_words(context['left'], text[max(0, start-500):start], True)
        after = _edge_words(context['right'], tail, False)
        if before or after:
            hits.add((before, after))
    if not hits:
        return '', ''
    # Do not splice two distinct occurrences of a printed number.
    return tuple(side[0] if len(set(side)) == 1 else '' for side in zip(*hits))


def witnesses(transcript, photos, numbers, deadline=None):
    raw = '\n'.join(p.get('text') or '' for p in photos)
    layout = locate(transcript, raw, numbers)
    notes = []
    for n, context in layout['contexts'].items():
        for photo in photos:
            text = photo.get('text') or ''
            edges = _at_number(n, context, text)
            if deadline is not None and time.time() < deadline and not all(edges) and photo.get('image_path'):
                path = Path(photo['image_path'])
                stat = path.stat()
                tight = _physical_text(str(path), stat.st_size, stat.st_mtime_ns)
                other = _at_number(n, context, tight)
                # Both views quote the very same local transcription at this blank.
                # The longer confirmed suffix/prefix includes any shorter one.
                edges = tuple(max(pair, key=len) for pair in zip(edges, other))
            for side, fragment in zip(('空前', '空后'), edges):
                if fragment:
                    notes.append(f'图{photo["image_number"]} 第{n}空{side}片段：{fragment}')
    return notes


def printed_notes(settings, photos, numbers, deadline):
    """Read an upright copy once; cache only a completed transcription of identical photographs."""
    if not photos or any(not p.get('image_path') for p in photos):
        return []
    paths = [Path(p['image_path']) for p in photos]
    originals = [p.read_bytes() for p in paths]
    key = hashlib.sha256(json.dumps([PROMPT, settings.local_model, settings.local_model_url, 'upright-v1',
                                     *[hashlib.sha256(data).hexdigest() for data in originals]]).encode()).hexdigest()
    cache = Path(settings.data_dir) / 'gap-print' / (key + '.json')
    try:
        transcript = json.loads(cache.read_bytes())
        if not (isinstance(transcript, dict) and isinstance(transcript.get('passage'), str)
                and isinstance(transcript.get('options'), dict) and set(transcript['options']) == set('ABCDEFG')
                and all(isinstance(v, str) for v in transcript['options'].values())):
            transcript = None
    except (OSError, ValueError, UnicodeError):
        transcript = None
    if transcript is None:
        transcript = transcribe(paths, originals, settings, True, deadline)
        temp_path = None
        try:
            cache.parent.mkdir(exist_ok=True, parents=True)
            with NamedTemporaryFile(dir=cache.parent, mode='w', encoding='utf8', delete=False) as temp:
                temp_path = Path(temp.name)
                json.dump(transcript, temp, ensure_ascii=False)
            temp_path.replace(cache)
        except OSError as error:
            logging.getLogger('autopilot').warning('本机卷面转录缓存未保存：%s', error)
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError as error:
                    logging.getLogger('autopilot').debug('卷面转录缓存临时文件未清理：%s', error)
    if not numbers:
        marks = [int(n) for n in re.findall(r'\[([1-9]\d?)\]', transcript['passage'])]
        if len(marks) == 5 and marks == list(range(marks[0], marks[0] + 5)):
            numbers = marks
        else:
            bank = _bank(transcript['passage'])
            numbers = [int(n) for n in _sections(bank[0] if bank else transcript['passage'], local=True)]
    return witnesses(transcript, photos, numbers, deadline)

