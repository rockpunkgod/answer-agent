"""Compare whole-image OCR line boxes, their order, text and scores on real photos."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys
from PIL import Image

sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import images,vision

def main():
    executable,internal,shadow=sys.argv[1:4]
    internal=Path(internal)
    source=Path(shadow)
    captures=[json.loads(x) for x in (source/"shadow-originals/receipts.jsonl").read_text("utf8").splitlines()]
    with TemporaryDirectory() as folder:
        samples=[]; jobs=[]; original=[]; used=set()
        for _,qid,mid,_,src in captures:
            if qid in used or not Path(src).is_file():continue
            used.add(qid)
            img=images._load(src)
            img.thumbnail((1000,1000))
            p=Path(folder)/f"{mid}.png";img.save(p)
            for upright,tight in [(False,False),(True,True)]:
                samples.append([qid,mid,upright,tight]);jobs.append([str(p),upright,tight])
                original.append(json.loads(json.dumps(vision.ocr(img,upright,tight_lines=tight))))
        args=dict(runtime=str(next((internal/"onnxruntime").rglob("onnxruntime.dll"))),
                  models=str(next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent),jobs=jobs)
        run=subprocess.run([executable],input=json.dumps(args).encode(),capture_output=True)
        if run.returncode:raise RuntimeError(f"native OCR exit {run.returncode}, "+run.stderr.decode(errors="replace")[-550:])
        trial=json.loads(run.stdout)
        details=[]
        for (q,m,u,t),a,b in zip(samples,original,trial,strict=True):
            pairs=list(zip(a,b))
            details.append(dict(q=q,u=u,t=t,base=len(a),trial=len(b),exact=a==b,
                                box=sum(i[0]==j[0] for i,j in pairs),text=sum(i[1]==j[1] for i,j in pairs),
                                scores=sum(i[2]==j[2] for i,j in pairs)))
        print(json.dumps(details))
        if trial!=original:
            # Only coordinates and aggregate counts are printed. Student text never leaves the comparison.
            for (q,m,u,t),a,b in zip(samples,original,trial):
                if a==b:continue
                for i,(x,y) in enumerate(zip(a,b)):
                    if x!=y:
                        print(json.dumps(dict(sample=[q,m,u,t],row=i,python_box=x[0],rust_box=y[0],
                                              same_text=x[1]==y[1],confidence_delta=y[2]-x[2])))
                        break
            raise AssertionError("whole-image OCR differs")
if __name__=="__main__":main()
