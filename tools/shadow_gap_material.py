"""Inspect printed gap-fill material in a frozen business shadow. Never sends answers.

Usage: python tools/shadow_gap_material.py <order-N directory> <candidate build>
"""
import argparse
import base64
from contextlib import closing
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpdesk.autopilot.config import load
from helpdesk.autopilot.gap_context import _bank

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


def write_json(path, value):
    temp = path.with_suffix(f'.{os.getpid()}.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf8')
    temp.replace(path)


def transcribe(paths, originals, settings, oriented):
    if settings.local_model_url.rstrip('/') != 'http://127.0.0.1:11434':
        raise ValueError('This shadow uses the local Ollama service only')
    if oriented:
        from helpdesk.autopilot.images import _load, upright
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
    request = urllib.request.Request('http://127.0.0.1:11434/api/chat', data=json.dumps(data).encode(),
                                     headers={'Content-Type': 'application/json'})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=90) as response:
        value = json.load(response)
    if not value.get('done') or value.get('done_reason') == 'length':
        raise ValueError('本地转录未完成')
    return json.loads(value['message']['content'])


def inspect(paths, photo_text, targets, destination, expected_sha):
    settings = load()
    originals = [p.read_bytes() for p in paths]
    hashes = [hashlib.sha256(image).hexdigest() for image in originals]
    if hashes != expected_sha:
        raise ValueError('图片与冻结回执不一致')
    first = None
    for oriented in (False, True):
        out = destination.with_name(destination.stem + '-upright.json') if oriented else destination
        cache = out.with_suffix('.transcription.json')
        if cache.is_file():
            cached = json.loads(cache.read_bytes())
            if cached['sha256'] != hashes or cached['model'] != settings.local_model:
                raise ValueError('已缓存的输入或模型发生变化')
            transcript = cached['read']
        else:
            started = time.monotonic()
            transcript = transcribe(paths, originals, settings, oriented)
            write_json(cache, dict(model=settings.local_model, sha256=hashes, read=transcript,
                                   seconds=round(time.monotonic() - started, 2)))
        numbers = list(targets)
        if not numbers:
            marks = [int(n) for n in re.findall(r'\[([1-9]\d?)\]', transcript['passage'])]
            if len(marks) == 5 and marks == list(range(marks[0], marks[0] + 5)):
                numbers = marks
        evidence = locate(transcript, photo_text, numbers)
        evidence.update(source_sha256=hashes, requested=numbers, needs_original_review=True)
        write_json(out, evidence)
        if oriented:
            first['upright_comparison'] = dict(same_targets=first['requested'] == numbers,
                                               unlocated=evidence['unlocated'], file=out.name)
            write_json(destination, first)
        elif numbers and not evidence['unlocated']:
            break
        first = evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('job', type=Path)
    parser.add_argument('version')
    args = parser.parse_args()
    job = args.job.resolve()
    order = int(job.name.split('-')[-1])
    data = json.loads((job / f'candidate-{args.version}-1' / f'{order}.json').read_bytes())
    index = {n: mid for mid, n in data['catalog']}
    shared = job / 'shared'
    photos = json.loads((shared / 'inputs.json').read_bytes())['photos']
    with closing(sqlite3.connect((shared / 'autopilot.db').as_uri() + '?mode=ro', uri=True)) as db:
        for task in data['tasks']:
            if task['kind'] != '七选五':
                continue
            ids = [index[n] for n in task['images']]
            if not ids:
                continue
            raw = [db.execute('SELECT text FROM messages WHERE id=?', (mid,)).fetchone()[0] or '' for mid in ids]
            meta = [photos[str(mid)] for mid in ids]
            out = job / f"local-print-{args.version}-task-{task['index']}.json"
            inspect([shared / 'originals' / p['file'] for p in meta], '\n'.join(raw), task['numbers'],
                    out, [p['sha'] for p in meta])


if __name__ == '__main__':
    main()

