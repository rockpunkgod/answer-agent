"""Real receipt, sender, unread-boundary and file-card replay. Writes only to disposable databases."""
import argparse
from collections import Counter
from contextlib import closing,ExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
import json,sqlite3,subprocess,sys,tempfile,shutil
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import cursor, reader as read, documents, config, vision
from helpdesk.autopilot.store import Store
from helpdesk.autopilot.delivery import DeliveryMixin

def record(m):
    return dict(side=m.side,sender=m.sender,kind=m.kind,text=m.text,box=list(map(int,m.box)),cut=bool(m.cut),sender_cut=bool(m.sender_cut),fingerprint=m.fingerprint,extra=m.extra)
def msg(v):
    y=v.get("y") or 0
    return vision.Message(v["side"],v.get("sender") or "",v["kind"],v.get("text") or "",v.get("box") or [0,y,100,y+22],
                          fingerprint=v.get("fingerprint") or "",cut=bool(v.get("cut")),sender_cut=bool(v.get("sender_cut")),extra=v.get("extra") or {})
class Reader(read.ReaderMixin,DeliveryMixin):pass
class Compare:
    def __init__(self,p):
        self.p=p;self.count=Counter();self.diff=Counter();self.ids=[]
    def call(self,op,**v):
        self.p.stdin.write(json.dumps(dict(op=op,**v),ensure_ascii=False)+"\n");self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())
    def check(self,k,w,a,identity=None):
        self.count[k]+=1
        if json.loads(json.dumps(w,ensure_ascii=False))!=a:
            self.diff[k]+=1
            if len(self.ids)<20:self.ids.append((k,identity))
def snapshot(root,py):
    with closing(sqlite3.connect(root/"rust.db")) as rs:py.db.backup(rs)
def contents(db):
    db.row_factory=sqlite3.Row
    return [[dict(r) for r in db.execute(sql)] for sql in [
        "select group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at,quote from messages order by id",
        "select * from questions order by id","select level,text,question_id,group_name from events order by id",
        "select key,value from kv order by key"]]
def comparison_rows(data):
    for rows in data:
        for r in rows:
            for field in ("quote","value"):
                if field in r and r[field] is not None:r[field]=json.loads(r[field])
    return data
def seed(path,g):
    path.mkdir(exist_ok=True);(path/"test-owned").touch();db=Store(path/"py.db");db.run("insert or ignore into groups(name,enabled)values(?,1)",(g,));return db
def settings(root):
    s=config.load();return NS(**dict(vars(s),data_dir=root)) if not hasattr(type(s),"data_dir") else s
def intake_cases(c,home,tmp):
    data=home/"autopilot.db"
    with closing(sqlite3.connect(data.as_uri()+"?mode=ro",uri=True)) as live:
        live.row_factory=sqlite3.Row
        recent=[r[0] for r in live.execute("select id from questions order by id desc limit 5")]
        for q in list(dict.fromkeys([51,56,106,142,168,170,198,262,264,269,276,*recent])):
            row=live.execute("select * from questions where id=?",(q,)).fetchone()
            if not row:continue
            allrows=list(live.execute("select * from messages where question_id=? and role='student' order by id",(q,)))
            if not allrows:continue
            for first in (False,True):
                root=tmp/f"intake-{q}-{first}";g=row["group_name"];py=seed(root,g);r=Reader();r.store=py
                st=config.load();st.data_dir=root;st.local_intent_enabled=False;r.settings=st
                raw=[]
                for m in allrows:
                    v=dict(m);v["extra"]={"quote":json.loads(v["quote"])} if v["quote"] else {};raw.append(v)
                req=[dict(record(msg(x)),image_path=x.get("image_path")) for x in raw]
                snapshot(root,py);at=row["created_at"];now=datetime.fromisoformat(at).timestamp()
                messages=[msg(v) for v in raw]
                photos=iter([(m["text"],m["image_path"]) for m in raw if m["kind"]=="image"])
                with patch.object(read,"now_iso",return_value=at),patch.object(read.time,"time",return_value=now),patch.object(read,"read_picture",side_effect=lambda *a,**k:next(photos)):
                    want=r.ingest(g,messages,first)
                passed=c.call("ingest",view=req,dir=str(root),group=g,at=at,epoch=now,first=first,settings=dict(ack_text=st.ack_text,reply_prefix=st.reply_prefix,staff_names=st.staff_names,local_intent_enabled=False))
                c.check("ingest.return",want,passed,q)
                with closing(sqlite3.connect(root/"rust.db")) as rs:
                    ref=comparison_rows(contents(py.db));actual=comparison_rows(contents(rs))
                    for i,k in enumerate(("messages","questions","events","kv")):c.check("ingest."+k,ref[i],actual[i],q)
                py.db.close()
        # Use actual quoted or named teacher replies. Exercise the same words at distinct delivery states.
        teachers=live.execute("select * from messages where role in ('human','staff') and kind='text' and length(text)>2 order by id desc").fetchall()
        cases=0
        for m in teachers:
            quote=json.loads(m["quote"] or "null");g=m["group_name"]
            students=live.execute("select distinct student from questions where group_name=? and created_at<=? order by id desc limit 80",(g,m["seen_at"])).fetchall()
            name=next((r[0] for r in students if r[0] and (r[0] in (m["text"] or "") or quote and r[0]==quote.get("sender"))),None)
            if not name:continue
            for status in ("READY","SENDING","SENT","HUMAN"):
                root=tmp/f"teacher-{m['id']}-{status}";py=seed(root,g);st=config.load();st.data_dir=root;r=Reader();r.store=py;r.settings=st;at=m["seen_at"];clock=datetime.fromisoformat(at);epoch=clock.timestamp()
                py.run("insert into questions(group_name,student,status,created_at,updated_at)values(?,?,?,?,?)",(g,name,status,at,epoch))
                snapshot(root,py)
                class Frozen(datetime):
                    @classmethod
                    def now(cls,tz=None):return clock.astimezone(tz) if tz else clock
                with patch.object(read,"datetime",Frozen),patch.object(read.time,"time",return_value=epoch):
                    out=r._human_reply(g,m["text"],quote)
                c.check("teacher.return",out,c.call("teacher",dir=str(root),group=g,text=m["text"],quote=quote,at=at,epoch=epoch),m["id"])
                with closing(sqlite3.connect(root/"rust.db")) as rs:
                    ref=comparison_rows(contents(py.db));actual=comparison_rows(contents(rs))
                    for j,k in ((1,"question"),(2,"event")):c.check("teacher."+k,ref[j],actual[j],m["id"])
                py.db.close()
            cases+=1
            if cases>=8:break
def anchor_cases(c,files):
    for i,case in enumerate(files):
        trace=case.get("decision") or {};at=trace.get("observed_at") or case["at"];ack=trace.get("ack_text","收到")
        rows=[msg(o) for o in case.get("view") or []];r=Reader();r.settings=NS(ack_text=ack)
        for single,context in ((True,False),(False,True)):
            r._recalled_rows=[];r._reloaded_rows=[]
            a=r._anchor(rows,case.get("tail") or [],at,allow_single=single,contextual_only=context)
            c.check("anchor", [a,r._recalled_rows,r._reloaded_rows],c.call("anchor",view=[record(m) for m in rows],tail=case.get("tail") or [],at=at,ack=ack,single=single,context=context),i)
def views(c,files,tmp,n):
    tested=Counter()
    for i,case in enumerate(files):
        pages=case.get("pages") or [];tail=case.get("tail") or []
        if not pages:continue
        kind=case["kind"];limit=max(2,n//5)
        if tested[kind]>=limit:continue
        tested[kind]+=1
        for mode in ("legacy","active","shadow"):
            root=tmp/f"view-{i}-{mode}";g=case["group"];py=seed(root,g);r=Reader();r.store=py;r._recalled_rows=[];r._reloaded_rows=[]
            trace=case.get("decision") or {};at=trace.get("observed_at") or case["at"];clock=datetime.fromisoformat(at);epoch=clock.timestamp();saved=case.get("saved") or {};bad=int(trace.get("exhausted") or 0)*2;st=config.load();st.data_dir=root;st.read_cursor_mode=mode;st.resync_after_hours=trace.get("stale_hours",12);r.settings=st
            py.run("update groups set initialized=1,error_count=?",(bad,));fields=("id","side","kind","sender","fingerprint","text","seen_at")
            for x in reversed(tail):
                if x.get("id") is None:continue
                py.run("insert or ignore into messages(group_name,role,id,side,kind,sender,fingerprint,text,seen_at) values(?,'old',?,?,?,?,?,?,?)",(g,*(x.get(k) for k in fields)))
            py.put("read_boundary:"+g,saved);py.put("send_ledger:"+g,case.get("ledger") or [])
            snapshot(root,py)
            initial=[msg(o) for o in pages[0]["rows"]]
            older=[dict(rows=[record(msg(o)) for o in p["rows"]],shift=None) for p in pages[1:]]
            frames=[NS(image=k) for k in range(len(pages))];layout=NS(chat=(0,0,800,500));r.title_matches=lambda *a:False
            r._older_pages=lambda *a:((j,f,layout) for j,f in enumerate(frames) if j and j<=a[-1])
            r._page_messages=lambda g,f,*a,**opts:[msg(o) for o in pages[f.image]["rows"]]
            r._chat_messages=lambda *a,**k:[]
            bottom=NS(confirmed=True,stable=True);dummy=NS(message_pages={},remember_page=lambda page,_,_2,rows:dummy.message_pages.update((id(m),page) for m in rows),claim_shadow_report=lambda *a:False)
            class Frozen(datetime):
                @classmethod
                def now(cls,tz=None):return clock.astimezone(tz) if tz else clock
            with patch.object(read,"datetime",Frozen),patch.object(read,"now_iso",return_value=at),patch.object(vision,"read_title",return_value=""),patch.object(cursor,"content_shift",return_value=None):
                try:
                    new,first=r._read_view(g,frames[0],layout,initial,"private-replay",dummy,bottom,0)
                    out={"first":first,"rows":[record(m) for m in new]}
                except (read.NavigationError,read.ViewportInterrupted) as e:out={"error":str(e)}
            previous=saved.get("version",1);actual=c.call("view",dir=str(root),settings=dict(read_cursor_mode=mode,ack_text=st.ack_text,resync_after_hours=st.resync_after_hours,history_recovery_pages=st.history_recovery_pages,staff_names=st.staff_names),group=g,view=[record(msg(o)) for o in pages[0]["rows"]],older=older,saved=saved,at=at,epoch=epoch,signature="private-replay",bottom=True,previous=previous if previous<4 else 0,group_state=dict(initialized=1,error_count=bad))
            c.check("read_view."+mode,out,actual,i);py.db.close()
def attachment_cases(c,home,tmp):
    st=config.load();cache=Path(st.wecom_cache_root);when=datetime.now().timestamp()
    doc=list(cache.glob("*/Cache/File/*/英语*.docx"))
    for p in doc[:3]:
        t="W 英语.docx\n"+f"{p.stat().st_size/1024:.1f}K";info=documents.card(t);seen=p.stat().st_mtime;path=documents.find(cache,info,seen);text=documents.message_text(info,cache,seen)
        c.check("attachment.word",dict(info=info,file=str(path) if path else None,text=text,unresolved=documents.unresolved(text)),c.call("documents",card=t,cache=str(cache),epoch=seen))
    folder=tmp/"one"/"Cache"/"File"/datetime.fromtimestamp(when).strftime("%Y-%m");folder.mkdir(parents=True);samples=list(("错题说明："+str(j)+"）\n").encode("gb18030") for j in (1,2))
    for name,raw in [("补充材料.txt",samples[0]),("课程.md",b"\xef\xbb\xbf"+"好的，想继续问方法".encode()),("长材料.txt",("甲"*12100).encode()),("压缩损坏.docx",b"broken"),("图片.pdf",b"%PDF-1.1\n%%EOF"),("测试.ppt",b"")]:
        file=folder/name;file.write_bytes(raw);t=f"{name}\n{len(raw)}B";info=documents.card(t);path=documents.find(tmp,info,when);text=documents.message_text(info,tmp,when)
        c.check("attachment.formats",dict(info=info,file=str(path) if path else None,text=text,unresolved=documents.unresolved(text)),c.call("documents",card=t,cache=str(tmp),epoch=when),name.rsplit(".",1)[-1])
def main(a):
    with tempfile.TemporaryDirectory(prefix="native-reader-") as d, subprocess.Popen([a.exe],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf8") as child:
        tmp=Path(d);c=Compare(child);files=[json.loads(p.read_bytes()) for p in sorted(a.data.glob("cursor-cases*/*/case.json"))]
        attachment_cases(c,a.data,tmp);intake_cases(c,a.data,tmp);anchor_cases(c,files);views(c,files,tmp,a.limit);child.stdin.close()
        if child.wait():raise RuntimeError("读位回放异常")
        print(json.dumps(dict(counts=c.count,differences=c.diff,ids=c.ids)));return bool(c.diff)
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("exe",type=Path);p.add_argument("data",type=Path);p.add_argument("--limit",type=int,default=40)
    raise SystemExit(main(p.parse_args()))

