"""Compare pixel masks, pen candidates, and separated black/red views of real papers."""
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3,sys,json,subprocess,hashlib
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import grading,images

def main():
    exe,home=sys.argv[1:3]
    db=sqlite3.connect((Path(home)/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)
    rows=db.execute("select question_id,id,image_path from messages where kind='image' and "
                    "(question_id in (98,108,115,116,202,209,210,212) or question_id>275) and image_path is not null order by id").fetchall()
    db.close()
    digest=lambda x:hashlib.sha256(x.tobytes()).hexdigest()
    with TemporaryDirectory() as tmp:
        expected=[];files=[];ids=[]
        for q,m,source in rows:
            if not Path(source).is_file():continue
            photo=images._load(source);photo.thumbnail((1600,1600))
            png=Path(tmp)/f"{q}-{m}.png";photo.save(png);files.append(str(png));ids.append((q,m))
            mask,col,sparse=grading._detect_mark_ink(photo);boxes=grading.red_marks(mask);black,red=grading.separate(photo,mask)
            expected.append([col,sparse,digest(mask),[list(v) for v in boxes],digest(black),digest(red)])
        p=subprocess.run([exe],input=json.dumps(dict(photos=files)).encode(),capture_output=True,check=True)
        actual=json.loads(p.stdout)
        diffs=[(q,m,[k for k in range(6) if a[k]!=b[k]]) for (q,m),a,b in zip(ids,expected,actual,strict=True) if a!=b]
        print(json.dumps(dict(tickets=sorted(set(q for q,_ in ids)),images=len(files),boxes=sum(len(a[3]) for a in expected),
                              sparse=sum(a[1] for a in expected),differences=diffs)))
        assert not diffs
if __name__=="__main__":main()
