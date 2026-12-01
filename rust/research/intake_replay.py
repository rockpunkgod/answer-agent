"""Compare Rust intake primitives to the 4a2558d reference on a read-only snapshot."""
import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from helpdesk.autopilot import common, images


def messages(db, executable):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        rows = list(reader.execute(
            "SELECT id, question_id, text FROM messages WHERE role='student' AND text IS NOT NULL ORDER BY id"))
    text = [row[2] for row in rows]
    expected = [[common.bare_ack(t), sorted(common.question_numbers(t)), common.quoted_text(t),
                 sorted(common.settled_numbers(t))] for t in text]
    payload = ''.join(json.dumps(t, ensure_ascii=False) + '\n' for t in text)
    for _ in range(3):
        p = subprocess.run([executable], input=payload, capture_output=True, encoding="utf-8", check=True)
        actual = [json.loads(line) for line in p.stdout.splitlines()]
        if len(actual) != len(expected):
            raise RuntimeError(f"Number of results differs: {len(actual)} vs {len(expected)}")
        bad = [(rows[i][0], rows[i][1]) for i, pair in enumerate(zip(actual, expected)) if pair[0] != pair[1]]
        if bad:
            raise RuntimeError(f"Different decisions at (message, question) {bad[:12]}")
    return {"student_messages":len(rows), "questions":len({q for _,q,_ in rows if q is not None}),
            "comparisons_per_message":4, "matching_rounds":3}


def originals(receipts, executable):
    captures = [json.loads(s) for s in receipts.read_text(encoding='utf-8').splitlines() if s.strip()]
    totals = Counter()
    for round_id in range(3):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            homes = [root / 'reference', root / 'rust']
            for h in homes:
                h.mkdir()
            for i, (_, order, mid, original_name, retained) in enumerate(captures):
                raw = Path(retained).read_bytes()
                local = root / f"原图-{i}{Path(original_name).suffix}"
                local.write_bytes(raw)
                one = Path(images.retain_original(local, homes[0]))
                run = subprocess.run([executable, homes[1], local], capture_output=True, check=True, encoding='utf-8')
                two = Path(run.stdout.strip())
                local.unlink()
                if not (one.name == two.name and one.read_bytes() == two.read_bytes() == raw
                        and two.stem == hashlib.sha256(raw).hexdigest()):
                    raise RuntimeError(f"Retained original mismatch at order {order}, message {mid}")
                if round_id == 0:
                    totals[order] += 1
            for h in homes:
                if list((h / 'originals').glob('*.partial')):
                    raise RuntimeError("Unpublished temporary files")
    return {"capture_revisions":len(captures), "orders":dict(totals), "matching_rounds":3}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    parser.add_argument("--bin", type=Path, required=True)
    opts = parser.parse_args()
    print(json.dumps({"text":messages(opts.db, opts.bin/'intake_text.exe'),
                      "photos":originals(opts.receipts, opts.bin/'retain_original.exe')},ensure_ascii=False))
