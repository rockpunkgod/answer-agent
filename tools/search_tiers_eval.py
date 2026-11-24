"""Acceptance check for the print reader behind search (print_text.py): Youdao versus the local model.

Reads the program's own records (read-only database) and photos; writes nothing to the repository.
For every distinct photo the program searched, it checks the candidates Zuoyebang already returned
against three texts: the photo OCR, Youdao's erased-image OCR (from the saved search record) and the
local model's print-only transcription (print_text.read_print, cached in the data folder).

    python tools/search_tiers_eval.py [--limit N]

No outside service is called. Searching Zuoyebang again with the rendered page (tier 3) is left to
the program itself with print_reader=local, so it runs at the program's pace on real questions.
Every new match is listed with its question id so a person can check it against the photo: a match
found only by the new reader counts as a gain only after that check.
Run it with the service stopped or off duty: the local model is shared with intent reading.
"""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpdesk.autopilot import config  # noqa: E402
from helpdesk.autopilot.print_text import read_print  # noqa: E402
from helpdesk.autopilot.search import confirm  # noqa: E402


def photos(settings):
    db = sqlite3.connect(f'file:{settings.db_path}?mode=ro', uri=True)
    by_sha = {}
    for path, text in db.execute("select image_path, text from messages where kind='image' and image_path!=''"):
        if Path(path).is_file():
            by_sha.setdefault(sha256(Path(path).read_bytes()).hexdigest(), (path, text or ''))
    seen = {}
    for qid, raw in db.execute('select id, search_result from questions where search_result is not null order by id'):
        for record in json.loads(raw).get('images', []):
            sha = record.get('image_sha256')
            if sha in by_sha and sha not in seen and record.get('candidates'):
                seen[sha] = (qid, record, *by_sha[sha])
    return list(seen.values())


def hit(text, record):
    matches, run = confirm(text or '', record.get('candidates') or [])
    return {m['candidate_id'] for m in matches}, run


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--limit', type=int, default=0)
    args = parser.parse_args()
    settings = config.load()
    rows = photos(settings)[:args.limit or None]
    tally, seconds, new = Counter(), [], []
    for qid, record, path, ocr in rows:
        before = record.get('status') == 'MATCHED'
        want = {m['candidate_id'] for m in record.get('matches') or []}
        youdao = (record.get('handwriting_erase') or {}).get('text') or ''
        started = time.time()
        local = read_print(path, settings)
        if not local.get('reused'):
            seconds.append(time.time() - started)
        ids_ocr, _ = hit(ocr, record)
        ids_youdao, _ = hit(youdao, record)
        ids_local, run_local = hit(local.get('text'), record)
        tally['photos'] += 1
        tally['local read failed'] += local.get('status') != 'CLEANED'
        if before:
            tally['program matched'] += 1
            tally['  kept by photo OCR'] += bool(ids_ocr & want)
            tally['  kept by Youdao text'] += bool(ids_youdao & want)
            tally['  kept by local text'] += bool(ids_local & want)
            tally['  local text picked another candidate'] += bool(ids_local - want)
        else:
            tally['program unconfirmed'] += 1
            if ids_local:
                tally['  confirmed by local text (check by hand)'] += 1
                new.append((qid, record.get('image'), sorted(ids_local), run_local))
        print(f'#{qid} image {record.get("image")}: matched={before} local={bool(ids_local)} run={run_local}', flush=True)
    print('\nresult')
    for key, value in tally.items():
        print(f'  {key}: {value}')
    if seconds:
        seconds.sort()
        print(f'  local read seconds: median {seconds[len(seconds) // 2]:.0f}, max {seconds[-1]:.0f} ({len(seconds)} new reads)')
    for qid, image, ids, run in new:
        print(f'  check by hand: #{qid} image {image} -> {ids} (run {run})')


if __name__ == '__main__':
    main()
