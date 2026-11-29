"""#262 latest-screen fragment and stored full manuscripts; only the first screenshot survived in its archive."""
import argparse,json,sqlite3,subprocess,tempfile,sys
from pathlib import Path
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import patch
from contextlib import closing
from PIL import Image
from reader_replay import Compare,Reader,seed,snapshot,record
from helpdesk.autopilot import cursor,vision,config
def run(a):
    folder=next(a.data.glob("cursor-cases*/20261129-125006-*-stale"));case=json.loads((folder/"case.json").read_bytes());source=Image.open(next((folder/"frames").glob("*.png"))).convert("RGB")
    layout=NS(chat=(0,0,*source.size),background=source.getpixel((source.width//2,2)));frame=NS(image=source);raw=vision.parse_chat(source,layout);latest=[m for m in raw if not m.cut];fragment=cursor.Viewport.top_cut(raw,layout)
    if fragment is None or fragment.thumb is None:raise ValueError("找不到当时保存的屏顶残片")
    with closing(sqlite3.connect((a.data/"autopilot.db").as_uri()+"?mode=ro",uri=True)) as db:
        wrong=db.execute("select image_path from messages where id=4174").fetchone()[0]
    own=json.loads((a.evidence/"delivery.json").read_bytes())["path"];wrong=next(p for p in json.loads((a.evidence/"cache.json").read_bytes()) if Path(p).read_bytes()!=Path(own).read_bytes())
    with tempfile.TemporaryDirectory(prefix="reader-edge-") as tmp,subprocess.Popen([a.exe],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf8") as child:
        c=Compare(child);tmp=Path(tmp);cut=tmp/"cut.png";fragment.thumb.save(cut);g=case["group"];at=case["at"];time=datetime.fromisoformat(at).timestamp();st=config.load()
        for i,(path,same,seen,retry) in enumerate([(own,True,False,False),(own,False,False,False),(wrong,True,False,False),(own,False,False,True),(wrong,True,False,True),(own,True,True,False)]):
            root=tmp/f"case{i}";store=seed(root,g);reader=Reader();reader.store=store;reader.settings=st
            thumb=Image.open(path).convert("RGB");thumb.thumbnail((fragment.thumb.width,900));t=root/"full.png";thumb.save(t);name=latest[0].sender if same else "另一位同学"
            page=vision.Message("left",name,"image",box=(16,40,16+thumb.width,40+thumb.height),thumb=thumb,fingerprint=vision.dhash(thumb,16));reader._chat_messages=lambda *a,**k:raw;reader._older_pages=lambda *a:(v for v in [(1,frame,layout)]);reader._page_messages=lambda *a,**k:[page]
            # A context row witnesses the physical original before this read, while leaving the read boundary empty.
            if seen:store.run("insert into messages(group_name,side,sender,kind,fingerprint,role) values(?,'left',?,'image',?,'context')",(g,name,page.fingerprint))
            if retry:store.run("update groups set last_error=? where name=?",(reader.UNREAD_GAP,g))
            snapshot(root,store)
            with patch.object(cursor,"content_shift",return_value=-1):
                try:result=[record(m) for m in reader._fresh_view(g,frame,layout,latest,at,burst=False,expected=3)]
                except Exception as e:expected=dict(error=str(e))
                else:expected=dict(rows=result,first=True)
            inp=[record(m) for m in latest]
            for n,m in enumerate(latest):
                if m.thumb is not None:
                    png=root/f"latest{n}.png";m.thumb.save(png);inp[n]["thumb"]=str(png)
            out=c.call("view",dir=str(root),settings=dict(read_cursor_mode="active",ack_text=st.ack_text,staff_names=st.staff_names),group=g,view=inp,older=[dict(rows=[dict(record(page),thumb=str(t))],shift=-1)],edge=str(cut),saved={},signature="edge_replay",at=at,epoch=time,expected=3,bottom=True,previous=1,group_state=dict(initialized=0,error_count=0,last_error=reader.UNREAD_GAP if retry else None))
            c.check("fragment",expected,out,i)
            if i==0:c.check("retained_own_full_photo",page.fingerprint,out["rows"][0]["fingerprint"],i)
            store.db.close()
        child.stdin.close();child.wait()
        print(json.dumps(dict(counts=c.count,differences=c.diff,scenarios=c.ids)));return bool(c.diff)
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("exe",type=Path);p.add_argument("data",type=Path);p.add_argument("evidence",type=Path);raise SystemExit(run(p.parse_args()))

