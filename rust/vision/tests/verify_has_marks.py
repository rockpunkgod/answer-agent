"""Compare the preclassification ink gate to the repository's real student photos and receipts."""
import json
import sqlite3
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import grading

def main():
    exe,home,internal=map(Path,sys.argv[1:4])
    db=sqlite3.connect((home/"autopilot.db").as_uri()+"?mode=ro",uri=True)
    queue=[];priors=[];expected=[];accepted=defaultdict(list)
    for q,grade in db.execute("SELECT id,grading FROM questions WHERE id IN (108,115,116,202,209,210,212,217,276,277,278,279,280,281,282,283) AND status!='SKIPPED' ORDER BY id"):
        records=json.loads(grade or "{}").get("images",[])
        for mid,path in db.execute("SELECT id,image_path FROM messages WHERE kind='image' AND question_id=? ORDER BY id",(q,)):
            if not path or not Path(path).is_file():continue
            observed=[r for r in records if r.get("message_id")==mid]
            queue.append(path);priors.append(observed)
            has=grading.has_marks(path)
            expected.append([has,[bool(grading._can_reuse_grade(r,path,'')) for r in observed]])
            accepted[q].append(has)
    db.close()
    data=dict(special=True,gate=True,photos=queue,priors=priors,runtime=str(next((internal/"onnxruntime").rglob("onnxruntime.dll"))),
              models=str(next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent))
    p=subprocess.run([exe],input=json.dumps(data,ensure_ascii=False).encode(),capture_output=True,check=True)
    actual=json.loads(p.stdout);diff=[i for i,(a,b) in enumerate(zip(actual,expected,strict=True)) if a!=b]
    print(json.dumps(dict(real_photos=len(queue),original_receipts=sum(map(len,priors)),positive=sum(v[0] for v in actual),
                          special={str(q):accepted[q] for q in (115,116,202,209,281)},mismatches=diff)),flush=True)
    assert not diff
if __name__=="__main__":main()

