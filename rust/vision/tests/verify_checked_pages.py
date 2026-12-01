"""Check original-photo ownership against the unmodified grade responses and production records."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from helpdesk.autopilot import checked_papers, grading, config

def read_db(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db

def main():
    executable, home, archive = map(Path, sys.argv[1:4])
    db = read_db(home/"autopilot.db")
    batches = []
    for question in db.execute("SELECT id,grading FROM questions WHERE status!='SKIPPED' AND grading IS NOT NULL ORDER BY id"):
        record = json.loads(question["grading"])
        for row in record.get("images", []):
            message = db.execute("SELECT id,image_path,text FROM messages WHERE id=?", (row.get("message_id"),)).fetchone()
            if message and message["image_path"] and Path(message["image_path"]).is_file():
                batches.append((question["id"], 0, dict(message), row))
    db.close()
    for round_id in range(1,4):
        old = archive/f"base210-{round_id}-order210"
        db = read_db(old/"autopilot.db")
        for photo in db.execute("SELECT id,image_path,text FROM messages WHERE kind='image' ORDER BY id"):
            key = grading._grade_key(photo["image_path"], config.Settings())
            row = json.loads((old/"u2-grade"/(key+".json")).read_bytes())
            batches.append((210, round_id, dict(photo), row))
        db.close()
    jobs = [dict(photo=photo, grade=row) for _,_,photo,row in batches]
    bank = config.bundle_dir()/"verified_papers.json"
    p = subprocess.run([executable, bank], input=json.dumps(jobs, ensure_ascii=False).encode(), capture_output=True, check=True)
    actual = json.loads(p.stdout)
    diffs, specific, label = [], {}, []
    changed_grades = changed_texts = 0
    for (q,round_id,photo,row), (work,ocr) in zip(batches, actual, strict=True):
        expected = checked_papers.reviewed_ink(row,photo)
        restored = checked_papers.restore_option_labels(photo)
        if work != expected or ocr != restored:
            diffs.append((q,round_id,photo["id"],work==expected,ocr==restored))
        changed_grades += row != work
        changed_texts += (photo.get("text") or "") != ocr
        if q == 210 and round_id:
            if ocr != (photo.get("text") or "") and "D. Writing an email using voice-to-text" in ocr:
                label.append(round_id)
            relevant = {r["number"]:r["correction"] for group in work["materials"] for r in group["items"]
                        if r.get("paired_mark_verified") and r["number"] in {"9","10","12","13"}}
            specific.setdefault(round_id,{}).update(relevant)
    print(json.dumps(dict(photos=len(batches), different_grade=changed_grades, different_text=changed_texts,
                          mismatches=diffs[:5], ticket210=specific, photographed_D=label),ensure_ascii=False))
    assert not diffs
    assert specific == {i:dict(zip(["9","10","12","13"],"DBDC")) for i in range(1,4)}
    assert sorted(label) == [1,2,3]

if __name__ == "__main__":
    main()

