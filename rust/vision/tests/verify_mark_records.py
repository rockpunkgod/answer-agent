"""Reapply independent red marks to all three frozen raw readings of the same original."""
import copy
import json
import sys
import subprocess
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import config,grading,desk_ink,bottom_ink

def main():
    exe,internal,root=map(Path,sys.argv[1:4])
    paths=[];records=[];expected=[];specific={}
    for case,pattern in [("209","history209-{}-pomc"),("31","prior31-{}-admarket")]:
        source=json.loads((root/(case+".json")).read_bytes())[0]
        for path in source["imgs"]:
            photo=grading._upright(path);mask,col,_=grading._detect_mark_ink(photo)
            mask,desk=desk_ink.recover(photo,mask,col);pair=bottom_ink.find(photo,mask,col)
            rounds=[];after=[]
            for i in range(1,4):
                key=grading._grade_key(path,config.Settings())
                raw=json.loads((root/pattern.format(i)/"u2-grade"/(key+".json")).read_bytes())
                rounds.append(raw);work=copy.deepcopy(raw)
                desk_ink.reconcile(work,{"image_path":path},desk,legacy="desk_ink" not in raw)
                bottom_ink.apply(work,pair,(work.get("red_marks") or 0)+1)
                all_rows=[r for g in work["materials"] for r in g["items"]]
                if case=="209" and desk:
                    specific.setdefault(case,[]).append([r["correction"] for r in all_rows if r.get("photographed_stem") and r["number"]=="2"])
                if case=="31" and pair:
                    specific.setdefault(case,[]).append([[r["student"],r["correction"]] for r in all_rows if r.get("bottom_pair_verified") and r["number"]=="31"])
                after.append(json.loads(json.dumps(work)))
            paths.append(path);records.append(rounds);expected.append(after)
    jobs=dict(photos=paths,archives=records,special=True,bank=str(config.bundle_dir()/"verified_papers.json"),
              runtime=str(next((internal/"onnxruntime").rglob("onnxruntime.dll"))),
              models=str(next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent))
    p=subprocess.run([exe],input=json.dumps(jobs,ensure_ascii=False).encode(),capture_output=True,check=True)
    actual=json.loads(p.stdout)
    mismatch=[(page,round_id) for page,(a,b) in enumerate(zip(expected,actual,strict=True),1) for round_id,(x,y) in enumerate(zip(a,b,strict=True),1) if x!=y]
    print(json.dumps(dict(images=len(paths),records=sum(map(len,records)),mismatches=mismatch,observed=specific)),flush=True)
    assert not mismatch and specific=={"209":[["C"]]*3,"31":[[["C","A"]]]*3}
if __name__=="__main__":main()

