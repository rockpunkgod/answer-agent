"""Replay #30's retained forwarded messages and seven genuine attachments on private database copies.
The popup pixels themselves were not retained. Viewport checks reconstruct the scroll document from the seven real thumbnails and recorded sender/time lines.
"""
import argparse
from collections import Counter
from contextlib import closing, ExitStack
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from PIL import Image, ImageDraw, ImageFont
from helpdesk.autopilot import images, records, record_pages, store
from helpdesk.autopilot.reader import ReaderMixin

def sha(im):return hashlib.sha256(im.tobytes()).hexdigest()
def descriptions(entries):
    return [{**{k:e[k] for k in ["sender","when","text","kind","top","bottom"]},
             "sha":sha(e["crop"]) if e["crop"] is not None else None} for e in entries]
def json_plain(v):return json.loads(json.dumps(v,default=lambda x:x.item()))
def fixture(data,temp):
    with closing(sqlite3.connect((data/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)) as src,closing(sqlite3.connect(temp/"snapshot.db")) as dst:
        src.backup(dst);src.row_factory=sqlite3.Row
        card=dict(src.execute("SELECT * FROM messages WHERE id=506 AND question_id=30 AND kind='record'").fetchone())
        materials=list(map(dict,src.execute("SELECT * FROM messages WHERE question_id=30 AND role='record' ORDER BY id")))
        source=list(map(dict,src.execute("SELECT id,sender,text,fingerprint,side,kind FROM messages WHERE id BETWEEN 470 AND 540 ORDER BY id DESC")))
    entries=[];lines=card["text"].splitlines()
    for m,line in zip(materials,lines[1:]):
        match=re.fullmatch(r"(.+?)\s+((?:\d{4}[-/])?\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?|(?:\d{1,2}:\d{2}(?::\d{2})?))：\[图片\]",line)
        if not match:raise AssertionError("历史发送行无法还原")
        crop=data/"thumbs"/f"{m['id']}.png";path=Path(m["image_path"])
        if not crop.is_file() or not path.is_file():raise FileNotFoundError("缺少第30单已存原图/缩略图")
        entries.append(dict(sender=match[1],when=match[2],text="",kind="image",crop=str(crop),path=str(path),ocr=m["text"]))
    if len(entries)!=7:raise ValueError("缺少真实转发记录")
    card["text"]=re.match(r"【学生转发了一段聊天记录：(.*)，共 \d+ 条】",lines[0])[1]
    return card,entries,source

def build_document(entries,temp):
    thumbs=[Image.open(e["crop"]).convert("RGB") for e in entries]
    w=max(im.width for im in thumbs)+160
    doc=Image.new("RGB",(w,sum(im.height+86 for im in thumbs)+30),"white")
    pen=ImageDraw.Draw(doc);font=ImageFont.truetype("C:/Windows/Fonts/msyh.ttc",16)
    pos=11;rows=[]
    for im,e in zip(thumbs,entries):
        label=f'{e["sender"]} {e["when"]}'
        pen.text((23,pos),label,font=font,fill=(90,90,90))
        rows.append(([23,pos,23+int(pen.textlength(label,font=font)),pos+20],label,1.))
        x,y=32,pos+32;doc.paste(im,(x+1,y+1));pen.rectangle((x,y,x+im.width+1,y+im.height+1),outline=(185,185,185))
        pos+=im.height+86
    path=temp/"retained-materials.png";doc.save(path)
    return doc,rows,path

def main(a):
    counts=Counter();diff=Counter()
    with tempfile.TemporaryDirectory(prefix="rust-records-private-") as t,subprocess.Popen([a.exe],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf-8") as proc:
        temp=Path(t);(temp/"test-owned").touch();card,entries,source=fixture(a.data,temp)
        def call(op,**request):
            proc.stdin.write(json.dumps(dict(op=op,**request),ensure_ascii=False)+"\n");proc.stdin.flush();return json.loads(proc.stdout.readline())
        def check(k,ref,actual):
            counts[k]+=1
            if json_plain(ref)!=actual:diff[k]+=1
        for rows in [source,source[:26],source[-29:]]:check("collapse",records.collapse_cards(rows),call("collapse",rows=rows))
        db1,db2=temp/"py.db",temp/"rs.db";shutil.copyfile(temp/"snapshot.db",db1)
        base=store.Store(db1);g=card["group_name"];now="2026-11-18T22:02:01+09:00";moment=1795006921.
        base.run("DELETE FROM messages WHERE role='record' AND question_id=30")
        base.run("DELETE FROM kv WHERE key='record_done:506'");base.run("DELETE FROM events")
        base.run("UPDATE messages SET text=? WHERE id=506",(card["text"],));base.run("UPDATE questions SET status='READY' WHERE id=30")
        base.db.close()
        with closing(sqlite3.connect(db1)) as db,closing(sqlite3.connect(db2)) as db_rs:db.backup(db_rs)
        tmpthumb=temp/"thumbs";tmpthumb.mkdir()
        base=store.Store(db1)
        class Reference(records.RecordMixin,ReaderMixin):pass
        r=Reference();r.store=base;r.settings=SimpleNamespace(data_dir=temp,thumbs_dir=tmpthumb,wecom_cache_root="",image_lookback_hours=72)
        r.retain_photo=lambda group,path:path
        py_entries=[dict(e,crop=Image.open(e["crop"]).convert("RGB")) for e in entries]
        lookup={sha(e["crop"]):e["path"] for e in py_entries};text={e["path"]:e["ocr"] for e in entries}
        def snapshot(db):
            db.row_factory=sqlite3.Row
            rows=[dict(v) for v in db.execute("SELECT id,sender,text,fingerprint,side,kind,image_path,role,seen_at FROM messages WHERE id=506 OR (role='record' AND question_id=30) ORDER BY id")]
            return dict(rows=rows,state=dict(db.execute("SELECT * FROM questions WHERE id=30").fetchone()),
                        events=[tuple(x) for x in db.execute("SELECT at,level,text,question_id,group_name FROM events ORDER BY id")],
                        marker=db.execute("SELECT value FROM kv WHERE key='record_done:506'").fetchone()[0])
        with ExitStack() as stack:
            for name,fn in [(images,"find_original"),(images,"original_text")]:
                stack.enter_context(patch.object(name,fn,side_effect=(lambda im,*_:lookup[sha(im)]) if fn=="find_original" else (lambda path:text[path])))
            stack.enter_context(patch.object(records,"now_iso",return_value=now));stack.enter_context(patch.object(store,"now_iso",return_value=now));stack.enter_context(patch.object(records.time,"time",return_value=moment))
            for status in ("first","repeat"):
                r._store_record(g,card,py_entries)
                call("store",db=str(db2),group=g,card=card,entries=entries,at=now,moment=moment)
                with closing(sqlite3.connect(db2)) as d:check("store."+status,snapshot(base.db),json_plain(snapshot(d)))
        base.db.close()
        doc,rows,file=build_document(entries,temp)
        def parse(im,f,rows,header,at_end):
            try:
                e=records.parse_record(im,rows=rows,header=header,at_end=at_end)
                ref=dict(entries=descriptions(e),header=records._body_top(rows),loading=records.loading(e))
            except ValueError as error:ref=dict(error=str(error))
            check("parse",ref,call("parse",image=str(f),rows=rows,header=header,end=at_end))
        parse(doc,file,rows,0,True)
        h=440;offsets=list(range(0,doc.height-h,159))+[doc.height-h]
        pages=[];rs_pages=[];frames=[]
        for i,y in enumerate(offsets):
            view=doc.crop((0,y,doc.width,y+h));f=temp/f"page-{i}.png";view.save(f)
            local=[([l,t-y,r,b-y],s,c) for (l,t,r,b),s,c in rows if 0<=(t+b)/2-y<h]
            pages.append((y,view,local));rs_pages.append(dict(offset=y,image=str(f),rows=local))
            shot=Image.new("RGB",(view.width,h+59),"white");shot.paste(view,(0,59));sf=temp/f"shot-{i}.png";shot.save(sf)
            shifted=[([l,t+59,r,b+59],s,c) for (l,t,r,b),s,c in local]
            shifted.insert(0,([20,25,160,54],"聊天记录",1.));frames.append(dict(image=str(sf),rows=shifted))
            parse(view,f,local,0,False);parse(view,f,local,0,True)
            if i:
                for expected in (None,y-offsets[i-1],0):
                    check("shift",record_pages.page_shift(pages[-2][1],view,expected),call("shift",a=rs_pages[-2]["image"],b=str(f),expected=expected))
        full,read=record_pages.assemble(pages);check("assemble",[sha(full),read],call("assemble",pages=rs_pages))
        class Feed:
            def __init__(self):self.i=0;self.scrolls=[];self.time=0;self.fail=False
            def capture(self):
                data=frames[min(self.i,len(frames)-1)];self.i+=1;image=Image.open(data["image"]).convert("RGB");image.rows=data["rows"]
                return SimpleNamespace(handle=111,image=image)
            def scroll(self,_,p,n):self.scrolls.append(n);return not self.fail
        class Flags:
            def is_set(self):return False
        ref=records.RecordMixin();ref.stop=Flags();ref.heartbeat=lambda:None
        for scroll_fail in (False,True):
            feed=Feed();feed.fail=scroll_fail
            with patch.object(records.time,"sleep",side_effect=lambda delay:setattr(feed,"time",feed.time+delay)),patch.object(records.time,"monotonic",side_effect=lambda:feed.time),patch.object(records,"record_windows",return_value=[111]),patch.object(records,"_scroll_info",return_value=None),patch.object(records.vision,"ocr",side_effect=lambda im:im.rows):
                try:result=dict(entries=descriptions(ref._read_pages(feed,111,3)),scroll=feed.scrolls)
                except (RuntimeError,ValueError) as e:result=dict(error=str(e),scroll=feed.scrolls)
            if not scroll_fail:
                counts["paged_entries"]=len(result.get("entries",[]))
                if counts["paged_entries"]!=7:raise AssertionError(result.get("error","转发记录未读全"))
            check("paged_flow",result,call("read",frames=frames,positions=[],fail=scroll_fail))
        proc.stdin.close()
        if proc.wait():raise RuntimeError("转发回放异常")
    print(json.dumps(dict(counts=counts,differences=diff,retained_images=len(entries),popup_frame_source="reconstructed_from_order_30")))
    return bool(diff)
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("exe",type=Path);p.add_argument("data",type=Path)
    raise SystemExit(main(p.parse_args()))

