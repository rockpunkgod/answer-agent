"""Check page-edge and desk-pen repairs with the original photographs and sibling controls."""
import json, sqlite3, subprocess, sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import grading,desk_ink,bottom_ink

def main():
    exe,home,internal,admarket=sys.argv[1:5]
    internal=Path(internal)
    db=sqlite3.connect((Path(home)/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)
    photos=[(str(q),p) for q,p in db.execute("select question_id,image_path from messages where question_id in (115,116,209,210,279,280) and kind='image' and image_path is not null order by id") if Path(p).is_file()]
    db.close()
    case=json.loads(Path(admarket).read_bytes())[0]
    photos.insert(0,(case["id"],case["imgs"][0]))
    with TemporaryDirectory() as tmp:
        expected=[]; paths=[]
        for i,(name,source) in enumerate(photos):
            image=grading._upright(source);out=Path(tmp)/f"{i}.png";image.save(out);paths.append(str(out))
            raw,col,_=grading._detect_mark_ink(image)
            mask,desk=desk_ink.recover(image,raw,col)
            bottom=bottom_ink.find(image,mask,col)
            expected.append(json.loads(json.dumps([sha256(mask.tobytes()).hexdigest(),desk,bottom])))
        args=dict(photos=paths,special=True,runtime=str(next((internal/"onnxruntime").rglob("onnxruntime.dll"))),
                  models=str(next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent))
        p=subprocess.run([exe],input=json.dumps(args).encode(),capture_output=True,check=True)
        actual=json.loads(p.stdout)
        mismatch=[(name,i,[k for k in range(3) if a[k]!=b[k]]) for i,((name,_),a,b) in enumerate(zip(photos,expected,actual,strict=True)) if a!=b]
        desks=[(name,[x["letter"] for x in a[1]["observations"]]) for (name,_),a in zip(photos,actual) if a[1]]
        bottoms=[(name,a[2]["number"],a[2]["student"],a[2]["letter"]) for (name,_),a in zip(photos,actual) if a[2]]
        print(json.dumps(dict(images=len(photos),desk=desks,bottom=bottoms,differences=mismatch),ensure_ascii=False))
        assert not mismatch and any(name=="209" and "C" in v for name,v in desks) and ("admarket","31","C","A") in bottoms
if __name__=="__main__":main()
