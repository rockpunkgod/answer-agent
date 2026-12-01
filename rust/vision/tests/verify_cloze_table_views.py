"""Compare row identity, isolated original-colour crops, printed context and handwritten B on real sheets."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import cloze_table, config, grading

def hash_image(image):
    return hashlib.sha256(image.tobytes()).hexdigest()

def observe(path):
    image = grading._upright(path)
    result = cloze_table._cloze_table(image)
    if result is None:
        return None
    nums, crops, bounds = result
    sheet, located = cloze_table._printed_blanks(image, bounds, {str(n) for n in crops})
    return dict(range=[nums.start,nums.stop],bounds=list(bounds),
                marks={str(n):[hash_image(a),hash_image(b),cloze_table._has_written_b(a)] for n,(a,b) in crops.items()},
                excerpts=hash_image(sheet) if sheet else None,located=sorted(located))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('exe',type=Path);parser.add_argument('home',type=Path);parser.add_argument('internal',type=Path)
    args=parser.parse_args()
    def offline(event,arguments):
        if event == 'socket.connect':
            raise RuntimeError('offline original-photo replay')
    sys.addaudithook(offline)
    installed=config.load(args.home)
    caches={p.stem for p in (args.home/'u2-grade').glob('*.json') if '选项表逐行' in (json.loads(p.read_bytes()).get('note') or '')}
    jobs=[];seen=set()
    with closing(sqlite3.connect((args.home/'autopilot.db').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        for ticket,path in db.execute("""SELECT m.question_id,m.image_path FROM messages m JOIN questions q ON q.id=m.question_id
            WHERE q.status!='SKIPPED' AND m.kind='image' AND m.image_path IS NOT NULL ORDER BY m.id"""):
            if path in seen or not Path(path).is_file():continue
            seen.add(path)
            if grading._grade_key(path,installed) in caches or ticket in (115,116,117,209,210):
                jobs.append((ticket,path))
    positives=0;marks=0;mismatches=0
    ort=next((args.internal/'onnxruntime').rglob('onnxruntime.dll'))
    models=next((args.internal/'rapidocr').rglob('PP-OCRv6_rec_small.onnx')).parent
    with subprocess.Popen([args.exe,ort,models],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding='utf8') as proc:
        for ticket,path in jobs:
            proc.stdin.write(json.dumps(path)+'\n');proc.stdin.flush()
            expected=observe(path);actual=json.loads(proc.stdout.readline())
            different=[] if actual==expected else [k for k in ((expected or actual) or {}) if (expected or {}).get(k)!=(actual or {}).get(k)]
            if different:mismatches+=1
            if expected:positives+=1;marks+=len(expected['marks'])
            print(json.dumps(dict(ticket=ticket,rows=len(expected['marks']) if expected else 0,differences=different)),flush=True)
        proc.stdin.close()
    print(f'{len(jobs)} original photos, {positives} tables, {marks} isolated corrections, {mismatches} unequal, hosted calls 0')
    assert positives and not mismatches
if __name__=='__main__':
    main()
