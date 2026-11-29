"""Compare four-way orientation and text column order starting at saved original files."""
from hashlib import sha256
from pathlib import Path
import json
import subprocess
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import images,vision

def main():
    exe,internal,shadow=sys.argv[1:4]
    first,last=(map(int,sys.argv[4:6]) if len(sys.argv)>=6 else (0,sys.maxsize))
    internal=Path(internal)
    captures=[json.loads(s) for s in (Path(shadow)/"shadow-originals/receipts.jsonl").read_text("utf8").splitlines()]
    jobs=[]; expected=[]; ids=[]
    for _,qid,mid,_,source in captures:
        if not first<=qid<=last or not Path(source).is_file():continue
        jobs.append([source,False,False]);ids.append((qid,mid))
        image=images._load(source);upright=images.upright(image)
        key=sha256(upright.tobytes()).hexdigest()
        angle=next(a for a in (0,90,270,180) if sha256(image.rotate(a,expand=True).tobytes()).hexdigest()==key)
        upright.thumbnail((2200,2200))
        rows=[r for r in vision.ocr(upright) if r[2]>0.5]
        text="\n".join(images._columns(rows,0,upright.width,2))
        expected.append([angle,key,sha256(text.encode("utf8")).hexdigest(),len(text)])
    data=dict(runtime=str(next((internal/"onnxruntime").rglob("onnxruntime.dll"))),
              models=str(next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent),jobs=jobs,handoff=True)
    run=subprocess.run([exe],input=json.dumps(data).encode(),capture_output=True)
    if run.returncode:raise RuntimeError(f"native OCR exit {run.returncode}, "+run.stderr.decode(errors="replace")[-350:])
    rows=json.loads(run.stdout)
    mismatches=[dict(q=q,m=m,py_angle=a[0],rs_angle=b[0],py_length=a[-1],rs_length=b[-1]) for ((q,m),a,b) in zip(ids,expected,rows,strict=True) if a!=b]
    print(json.dumps(dict(tickets=sorted(set(q for q,_ in ids)),images=len(ids),same_orientation=sum(a[:2]==b[:2] for a,b in zip(expected,rows)),
                          same_text=sum(a[2:]==b[2:] for a,b in zip(expected,rows)),mismatches=mismatches)))
    assert not mismatches
if __name__=="__main__":main()
