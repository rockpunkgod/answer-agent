"""Compare pre-click boundaries and three-valued receipt search on recorded real messages."""
import argparse
from collections import Counter
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import vision
from helpdesk.autopilot.common import _row
from helpdesk.autopilot.delivery import DeliveryMixin,NavigationError
from helpdesk.autopilot.reader import ReaderMixin
from helpdesk.autopilot.store import Store


def message(row):
    return vision.Message(row["side"],row.get("sender") or "",row["kind"],text=row.get("text") or "",
        box=tuple(row.get("box",())),fingerprint=row.get("fingerprint") or "",cut=row.get("cut",False),
        sender_cut=row.get("sender_cut",False))


def row(m):
    return dict(_row(m),text=m.text,box=[int(x) for x in m.box],cut=bool(m.cut),sender_cut=bool(m.sender_cut))


class Ref(DeliveryMixin,ReaderMixin):
    def __init__(self,store,pages):
        self.store=store;self.pages=pages
    def _latest_delivery_view(self,group):return self._page(0)
    def heartbeat(self):pass
    def _check_delivery_group(self,*args):pass
    def _page(self,i):return SimpleNamespace(image=i),SimpleNamespace(chat=self.pages[i]["chat"])
    def _older_pages(self,group,frame,layout,count):
        for i in range(1,min(1+count,len(self.pages))):yield (i,*self._page(i))
    def _chat_messages(self,index,layout):return [message(r) for r in self.pages[index]["rows"]]


def cases(data,full,store):
    for f in sorted(data.glob("cursor-cases*/*/case.json")):
        d=json.loads(f.read_text(encoding="utf-8"))
        # Cursor archives contain y, without full bubble rectangles. Recoveries
        # below use complete recorded bubbles, so no synthetic box is supplied.
        rows=[r for r in d.get("view") or [] if not r.get("cut")]
        if not rows:continue
        pages=[dict(chat=[0,0,0,0],rows=rows)]
        for i,r in enumerate(rows):
            if r["side"]!="right" or r["kind"]!="text" or not r.get("text"):continue
            noncenter=[x for x in rows[:i] if x["side"]!="center"]
            if len(noncenter)<2:continue
            before=dict(version=4,tail=[_row(message(x)) for x in noncenter[-4:]])
            yield d["group"],pages,before,r["text"],"archived_complete"
            break
        if d.get("ledger"):
            prior=d["ledger"][-1]
            last=[r for r in rows if r["side"]!="center"]
            before=dict(version=4,tail=[_row(message(x)) for x in last[-4:]])
            yield d["group"],pages,before,prior["text"],"archived_ledger"
    if full is None:return
    from PIL import Image
    from helpdesk.autopilot import config
    reader=ReaderMixin();reader.settings=config.load()
    sys.path.insert(0,str(full.parent))
    from scope import GROUPS
    for f in sorted(full.glob("*.png")):
        group=GROUPS[int(f.stem.split("-")[-2])-1]
        with Image.open(f) as img:image=img.convert("RGB")
        layout=vision.detect_layout(image)
        messages=reader._chat_messages(image,layout)
        pages=[dict(chat=layout.chat,rows=[row(m) for m in messages])]
        prior=[]
        for m in messages:
            if m.side=="right" and m.kind=="text" and m.text:
                yield group,pages,dict(version=4,tail=[_row(x) for x in prior[-4:]]),m.text,"whole_window"
            if m.side!="center" and not m.cut:prior.append(m)
        last=store.one("SELECT answer FROM questions WHERE group_name=? AND status='SENT' ORDER BY id DESC LIMIT 1",(group,))
        if last and last["answer"]:
            yield group,pages,dict(version=4,tail=[_row(x) for x in prior[-4:]]),last["answer"].split("\n")[0],"whole_window"


def run(args):
    counts=Counter();verdicts=Counter();bad=Counter()
    with tempfile.TemporaryDirectory(prefix="rust-readback-") as tmp:
        db=Path(tmp)/"snapshot.db"
        with closing(sqlite3.connect((args.data/"autopilot.db").as_uri()+"?mode=ro",uri=True)) as src,closing(sqlite3.connect(db)) as dest:src.backup(dest)
        store=Store(db)
        try:
            with subprocess.Popen([args.executable,db],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8") as p:
                try:
                    for group,pages,before,body,kind in cases(args.data,args.full,store):
                        ref=Ref(store,pages)
                        try:boundary=ref._delivery_receipts(group,body)
                        except NavigationError as e:boundary={"error":str(e)}
                        recovered=ref._recover_delivery(group,body,before)
                        detail={};found=ref._find_sent(group,body,detail=detail)
                        wanted=dict(boundary=boundary,recovered=recovered,found=found,after_anchor=bool(detail.get("after_anchor")))
                        counts[kind]+=1;verdicts[str(recovered)]+=1
                        p.stdin.write(json.dumps(dict(group=group,pages=pages,before=before,body=body),ensure_ascii=False)+"\n")
                        p.stdin.flush();got=json.loads(p.stdout.readline())
                        for k in wanted:
                            if got[k]!=wanted[k]:bad[k]+=1
                finally:p.stdin.close()
                if p.wait():raise RuntimeError("native receipt replay failed")
        finally:store.db.close()
    print(json.dumps(dict(cases=counts,verdicts=verdicts,differences=bad)));return int(bool(bad) or not counts)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("executable",type=Path);p.add_argument("data",type=Path);p.add_argument("--full",type=Path)
    raise SystemExit(run(p.parse_args()))
