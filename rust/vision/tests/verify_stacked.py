"""Rebuild the two per-row observation images for #230 from its original, applying only the historical responses."""
import copy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import grading,stacked_margin,config

def main():
    exe,internal,archive=map(Path,sys.argv[1:4]);cases=[];photos=[];expected=[]
    with TemporaryDirectory() as temp:
        for i in range(1,4):
            capture=json.loads((archive/f"official-{i}"/"230.json").read_bytes())
            base=capture["tasks"][0]["grade"]["images"][0]
            key=base["source_key"]
            db=sqlite3.connect((archive/"shared/autopilot.db").as_uri()+"?mode=ro",uri=True)
            path=db.execute("select image_path from messages where id=?",(base["message_id"],)).fetchone()[0];db.close()
            observations=json.loads((archive/"shared/u2-margin"/(key+".rows.json")).read_bytes())
            image=grading._upright(path);mask,_=grading.mark_ink(image)
            views=stacked_margin.panels(image,mask,stacked_margin.rows_for_review(base),grading.red_marks(mask))
            images=[[list(im.size),sha256(im.tobytes()).hexdigest()] for im in views]
            # Obtain the expected record using the local .rows.json; the model endpoint is never contacted.
            record=copy.deepcopy(base)
            assert stacked_margin.review(record,path,key,config.Settings(data_dir=archive/"shared"),allow_model=False)
            cases.append(dict(key=key,grade=base,receipt=observations,data_dir=str(Path(temp)/f"worker-{i}")))
            photos.append(path);expected.append([True,images,record])
        job=dict(special=True,photos=photos,margin=cases,runtime=str(next((internal/"onnxruntime").rglob("onnxruntime.dll"))),
                 models=str(next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent))
        proc=subprocess.run([exe],input=json.dumps(job,ensure_ascii=False).encode(),capture_output=True,check=True)
        trial=json.loads(proc.stdout)
        diffs=[(i,[j for j in range(3) if a[j]!=b[j]]) for i,(a,b) in enumerate(zip(trial,expected,strict=True),1) if a!=b]
        print(json.dumps(dict(ticket=230,rounds=len(trial),panels=sum(len(t[1]) for t in trial),
            letters=[r.get("margin_letter") for g in trial[0][2]["materials"] for r in g["items"]],mismatches=diffs)),flush=True)
        assert not diffs
if __name__=="__main__":main()

