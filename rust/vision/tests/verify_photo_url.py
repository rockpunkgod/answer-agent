"""Compare the complete encoded image URL used in the writing model request without a network call."""
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from PIL import Image
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import images,writing_units

def main():
    exe,internal,shadow=map(Path,sys.argv[1:4])
    receipts=[json.loads(s) for s in (shadow/"shadow-originals/receipts.jsonl").read_text("utf8").splitlines()]
    jobs=[];expected=[];ids=[]
    H=lambda s:sha256(s.encode()).hexdigest()
    for _,q,mid,_,p in receipts:
        if q not in (276,279) or not Path(p).is_file():continue
        raw=images.original_text(p);ids.append((q,mid))
        for side in [2048,1600,512]:
            with Image.open(p) as original:
                expected.append([H(writing_units.image_part(original,side)["image_url"]["url"]),
                                 H(writing_units.encode_image(p,side)["image_url"]["url"]),H(raw)])
            jobs.append((p,side))
    data=dict(jobs=jobs,writing=True,runtime=str(next((internal/"onnxruntime").rglob("onnxruntime.dll"))),
              models=str(next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent))
    p=subprocess.run([exe],input=json.dumps(data).encode(),capture_output=True,check=True)
    actual=json.loads(p.stdout);diffs=[(i,[k for k in range(3) if a[k]!=b[k]]) for i,(a,b) in enumerate(zip(expected,actual,strict=True)) if a!=b]
    print(json.dumps(dict(photos=len(ids),three_sizes=len(jobs),identical=sum(a==b for a,b in zip(actual,expected)),differences=diffs)),flush=True)
    assert not diffs
if __name__=="__main__":main()

