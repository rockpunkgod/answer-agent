"""Compare complete upload bodies against retained photo files without sending anything."""
import json
import sqlite3
import subprocess
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot.youdao import _upload_bytes
from helpdesk.autopilot.zyb_search import fit_for_upload


def receipt(data, function):
    try:
        body = function(data)
    except (OSError, ValueError):
        return None
    return [body is data, sha256(body).hexdigest()]


def main():
    exe, home = map(Path, sys.argv[1:3])
    db = sqlite3.connect((home / 'autopilot.db').resolve().as_uri() + '?mode=ro', uri=True)
    sources = [Path(r[0]) for r in db.execute(
        "SELECT DISTINCT m.image_path FROM messages m JOIN questions q ON q.id=m.question_id "
        "WHERE q.status!='SKIPPED' AND length(m.image_path)>0 ORDER BY m.id")]
    db.close()
    cases, expected, seen = [], [], set()
    counts = Counter()
    with TemporaryDirectory() as work:
        def add(path, limit, group):
            data = path.read_bytes()
            rows = [receipt(data, lambda raw: fit_for_upload(raw, limit=limit)), receipt(data, _upload_bytes)]
            cases.append([str(path), limit])
            expected.append(rows)
            counts.update([group + ':' + '/'.join('reject' if v is None else 'original' if v[0] else 'copy' for v in rows)])
        for path in sources:
            if not path.is_file():
                continue
            key = sha256(path.read_bytes()).digest()
            if key in seen:
                continue
            seen.add(key)
            add(path, 1_000_000, 'real')
        largest = max((p for p in sources if p.is_file()), key=lambda p: p.stat().st_size)
        add(largest, 50_000, 'small-limit')
        for ext in ('.jpg', '.png'):
            sample = next((p for p in sources if p.is_file() and p.suffix.lower() in ([ext, '.jpeg'] if ext == '.jpg' else [ext])), None)
            if sample:
                raw = sample.read_bytes()
                cut = Path(work) / ('interrupted' + ext)
                cut.write_bytes(raw[:len(raw)//2])
                add(cut, 1_000_000, 'truncated')
        child = subprocess.run([exe], input=json.dumps(cases).encode(), capture_output=True, check=True)
    actual = json.loads(child.stdout)
    diff = [(i, [j for j in range(2) if a[j] != b[j]]) for i, (a,b) in enumerate(zip(actual, expected, strict=True)) if a!=b]
    print(json.dumps(dict(originals=len(seen), counts=counts, differences=diff[:20])), flush=True)
    assert cases and not diff


if __name__ == '__main__':
    main()
