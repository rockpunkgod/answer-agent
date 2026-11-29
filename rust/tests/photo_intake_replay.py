"""Recover original/clearer files for actual #62, #262, #269 and #276 images in isolated database copies."""
import argparse
from collections import Counter
from contextlib import closing,ExitStack
import hashlib,json,shutil,sqlite3,subprocess,sys,tempfile
from datetime import datetime,timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from PIL import Image,ImageOps
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import images,vision
from helpdesk.autopilot.reader import ReaderMixin
from helpdesk.autopilot.store import Store

def key(im):return hashlib.sha256(im.convert("RGB").tobytes()).hexdigest()
def run(a):
    counters=Counter();differences=Counter()
    with tempfile.TemporaryDirectory(prefix="photo-recovery-rust-") as td,subprocess.Popen([a.exe],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf8") as p:
        root=Path(td);(root/"test-owned").touch();thumbs=root/"thumbs";thumbs.mkdir()
        def call(op,**v):
            p.stdin.write(json.dumps(dict(op=op,**v),ensure_ascii=False)+"\n");p.stdin.flush();return json.loads(p.stdout.readline())
        def check(k,py,rs):
            counters[k]+=1
            if py!=rs:differences[k]+=1
        with closing(sqlite3.connect((a.data/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)) as live,closing(sqlite3.connect(root/"base.db")) as dup:live.backup(dup)
        with closing(sqlite3.connect(root/"base.db")) as base:
            base.row_factory=sqlite3.Row
            selected=[]
            for q in (62,262,269,276):
                options=base.execute("SELECT * FROM messages WHERE question_id=? AND kind='image' AND role IN ('student','context') AND image_path IS NOT NULL ORDER BY id",(q,)).fetchall()
                available=[dict(m) for m in options if (a.data/"thumbs"/f"{m['id']}.png").is_file() and Path(m["image_path"]).is_file()]
                selected.extend(available[:2])
        if len(selected)<4:raise ValueError("缺少已存业务图片")
        # The archived preview folder contains decoded photos, not the original window chrome.
        # Rebuild the plain window border around the preserved pixels; use a different retained thumbnail for a negative.
        for n,file in enumerate(sorted((a.data/"photo-previews").glob("*.png"))):
            im=Image.open(file).convert("RGB");im.thumbnail((800,720))
            for margin in (24,65):
                display=ImageOps.expand(im,border=margin,fill=(31,31,31));window=root/f"preview{n}.png";display.save(window)
                matching=root/f"preview-thumb{n}.png";small=im.copy();small.thumbnail((280,280));small.save(matching)
                for thumb in (matching,a.data/"thumbs"/f"{selected[(n+1)%len(selected)]['id']}.png"):
                    prev=images.preview_photo(display,Image.open(thumb).convert("RGB"));check("preview",key(prev) if prev is not None else None,call("preview",window=str(window),thumb=str(thumb)))
                    counters["preview.positive" if prev is not None else "preview.negative"]+=1
        store=None
        try:
            for data,reference in ((next(m for m in selected if m["question_id"]==q),v) for q in dict.fromkeys(m["question_id"] for m in selected) for v in ("missing","compressed","old_gone","unmatched","repeat")):
                for f in ("py.db","rust.db"):
                    if reference!="repeat":shutil.copyfile(root/"base.db",root/f)
                store=Store(root/"py.db");db=store.db
                q=data["question_id"];g=data["group_name"]
                rows=[m for m in selected if m["question_id"]==q];sources={};texts={};ids=[m["id"] for m in rows];supports=[]
                moment=datetime.now().astimezone();since=(moment-timedelta(hours=2)).isoformat(timespec="seconds")
                if reference!="repeat":
                    store.run("UPDATE questions SET status='SENT'")
                    store.run("UPDATE questions SET status='READY' WHERE id=?",(q,))
                    store.run("UPDATE messages SET seen_at='2020-01-01' WHERE question_id=?",(q,))
                    store.run("DELETE FROM events")
                for m in rows:
                    mid=m["id"];thumb=thumbs/f"{mid}.png";shutil.copyfile(a.data/"thumbs"/f"{mid}.png",thumb)
                    target=Path(m["image_path"]);small=root/f"small-{mid}.png";im=Image.open(thumb).convert("RGB");im.save(small)
                    if reference!="repeat":
                        store.run("UPDATE messages SET seen_at=?,image_path=? WHERE id=?",(moment.isoformat(),None if reference in ("missing","unmatched") else str(small) if reference=="compressed" else str(root/f"gone-{mid}.png"),mid))
                        store.run("DELETE FROM kv WHERE key IN (?,?)",(f"original_tries:{mid}",f"original_upgrade:{mid}"))
                    path=str(small) if reference=="old_gone" else str(target)
                    sources[key(im)]=None if reference in ("unmatched","repeat") else path;texts[path]=m["text"]
                if reference!="repeat":
                    with closing(sqlite3.connect(root/"rust.db")) as other:db.backup(other)
                class End(Exception):pass
                class Reader(ReaderMixin):
                    def open_group(self,group):raise End()
                    def retain_photo(self,group,path):return str(path) if Path(path).is_file() else None
                reader=Reader();reader.store=store;reader.settings=SimpleNamespace(data_dir=root,thumbs_dir=thumbs,wecom_cache_root="",image_lookback_hours=72)
                waiting=False
                with ExitStack() as stack:
                    stack.enter_context(patch.object(images,"find_original",side_effect=lambda im,*_:sources.get(key(im))))
                    stack.enter_context(patch.object(images,"original_text",side_effect=lambda p:texts[str(p)]))
                    try:reader.fetch_originals(g)
                    except End:waiting=True
                actual=call("cached",dir=str(root),group=g,since=since,sources=sources,texts=texts)
                check(reference+".pending",waiting,bool(actual))
                def observe(c):
                    return [tuple(r) for r in c.execute("SELECT id,image_path,text FROM messages WHERE question_id=? ORDER BY id",(q,))],\
                        [tuple(r) for r in c.execute("SELECT level,text,group_name FROM events ORDER BY id")],\
                        [tuple(r) for r in c.execute("SELECT key,value FROM kv WHERE key LIKE 'original_%' ORDER BY key")]
                with closing(sqlite3.connect(root/"rust.db")) as rs:
                    python,rust=observe(db),observe(rs)
                    for i,name in enumerate(["messages","events","flags"]):check(reference+"."+name,python[i],rust[i])
                store.db.close();store=None
        finally:
            if store:store.db.close()
        p.stdin.close()
        if p.wait():raise RuntimeError("原图恢复回放异常")
    print(json.dumps(dict(counts=counters,differences=differences)))
    return bool(differences)
if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("exe",type=Path);parser.add_argument("data",type=Path)
    raise SystemExit(run(parser.parse_args()))

