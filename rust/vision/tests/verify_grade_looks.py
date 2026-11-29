"""Join independently stored upper/lower and black/red readings from business receipts."""
import json
import sqlite3
import sys
from pathlib import Path
import subprocess
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import grading,config

def main():
    exe,home=map(Path,sys.argv[1:3]);db=sqlite3.connect((home/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)
    records={}
    for q,data in db.execute("select id,grading from questions where status!='SKIPPED' and grading is not null"):
        for r in json.loads(data or "{}").get("images",[]):
            if r.get("status")=="GRADED" and r.get("source_key"):records[r["source_key"]]=(q,r)
    db.close()
    for file in (home/"u2-grade").glob("*.json"):
        if file.stem not in records:records[file.stem]=(0,json.loads(file.read_bytes()))
    cases=[];expected=[];nums=[];rows=0
    for q,record in records.values():
        looks=record.get("looks")
        if not isinstance(looks,list) or len(looks)!=4 or not all(isinstance(v.get("materials"),list) for v in looks):continue
        pen="红笔" if record.get("red_marks") else "铅笔或黑笔"
        raw=[json.dumps(v,ensure_ascii=False) for v in looks[:2]]
        halves=[grading._combine(looks[i],looks[i+2],pen) for i in range(2)]
        parsed=[grading._parse(v) for v in raw]
        plain=[grading._plain_marks(v) for v in looks[:2]]
        merged=grading._merge(halves);rows+=sum(len(m["items"])for m in merged["materials"])
        expected.append([halves,merged,parsed,plain]);nums.append(q)
        cases.append(dict(looks=looks,pen=pen,raw=raw))
    p=subprocess.run([exe],input=json.dumps(cases,ensure_ascii=False).encode(),capture_output=True,check=True)
    trial=json.loads(p.stdout)
    errors=[(index,nums[index],[i for i in range(4) if a[i]!=b[i]]) for index,(a,b) in enumerate(zip(expected,trial,strict=True)) if a!=b]
    print(json.dumps(dict(unique_papers=len(cases),looks=4*len(cases),result_rows=rows,mismatch=errors[:10])),flush=True)
    assert cases and not errors
if __name__=="__main__":main()

