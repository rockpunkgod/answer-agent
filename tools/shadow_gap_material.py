"""Inspect printed gap-fill material in a frozen business shadow. Never sends answers.

Usage: python tools/shadow_gap_material.py <order-N directory> <candidate build>
"""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpdesk.autopilot.config import load
from helpdesk.autopilot.gap_local import locate, transcribe

def write_json(path, value):
    temp = path.with_suffix(f'.{os.getpid()}.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf8')
    temp.replace(path)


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

