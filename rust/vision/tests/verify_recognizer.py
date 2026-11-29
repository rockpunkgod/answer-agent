"""Check native OCR on reference detector crops from real received papers."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import subprocess
import sys
import numpy as np
from PIL import Image
from rapidocr import RapidOCR
from rapidocr.ch_ppocr_rec.typings import TextRecInput

sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import images

def main():
    executable, internal, shadow = sys.argv[1:4]
    internal=Path(internal)
    models=next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent
    runtime=next((internal/"onnxruntime").rglob("onnxruntime.dll"))
    rows=[json.loads(l) for l in (Path(shadow)/"shadow-originals/receipts.jsonl").read_text("utf8").splitlines()]
    engine=RapidOCR(params={"Global.model_root_dir":str(models),"EngineConfig.onnxruntime.intra_op_num_threads":4,
                            "EngineConfig.onnxruntime.inter_op_num_threads":1,"Global.log_level":"error"})
    qids=set()
    with TemporaryDirectory() as directory:
        jobs=[]; expected=[]
        for _,q,_,_,path in rows:
            if q in qids or not Path(path).is_file(): continue
            image=images._load(path); image.thumbnail((1000,1000))
            pre,op=engine.preprocess_img(np.asarray(image))
            boxes,_=engine.detect_and_crop(pre,op)
            if not boxes: continue
            crops=boxes[::max(1,len(boxes)//14)][:14]
            paths=[]
            for i,ch in enumerate(crops):
                out=Path(directory)/f"{q}-{i}.png"; Image.fromarray(ch).save(out); paths.append(str(out))
            jobs.append(paths); qids.add(q)
            one=[]
            for use_cls in (False,True):
                arr=engine._load_cls_model()(crops).img_list if use_cls else crops
                readings=engine._load_rec_model()(TextRecInput(img=arr))
                one.append([list(v) for v in zip(readings.txts,readings.scores)])
            expected.append(one)
        args=dict(runtime=str(runtime),models=str(models),jobs=jobs)
        process=subprocess.run([executable],input=json.dumps(args).encode(),capture_output=True)
        if process.returncode:
            raise RuntimeError(f"Rust recognizer exited {process.returncode}: "+process.stderr.decode(errors="replace")[-550:])
        actual=json.loads(process.stdout)
        joined=[(a,b) for A,B in zip(actual,expected,strict=True) for aa,bb in zip(A,B,strict=True) for a,b in zip(aa,bb,strict=True)]
        print(json.dumps(dict(tickets=sorted(qids),crops=sum(map(len,jobs)),compared=len(joined),
                              exact_text=sum(a[0]==b[0] for a,b in joined),exact_score=sum(a[1]==b[1] for a,b in joined),
                              max_score_delta=max(abs(a[1]-b[1]) for a,b in joined))))
        assert actual==expected, "native classifier/recognizer differs on detected crops"
if __name__=="__main__":main()
