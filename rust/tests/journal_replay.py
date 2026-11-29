"""Run original send_due against the Rust journal, stopping both at the same persistence boundaries."""
import argparse
from collections import Counter
from contextlib import closing, ExitStack
from datetime import datetime
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot.delivery import DeliveryMixin,NavigationError
from helpdesk.autopilot.store import Store
from helpdesk.autopilot import segments
from helpdesk.autopilot import delivery_queue as queue

STAMP=datetime.fromisoformat("2026-11-29T23:00:00+09:00")
EPOCH=STAMP.timestamp()


class StopHere(Exception):
    pass


class Comparison:
    def __init__(self,executable,sql,reference):
        self.process=subprocess.Popen([executable,sql],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8")
        self.native=Store(sql)
        self.ref=Store(reference)
        self.counts=Counter()
        self.diffs=[]

    def ipc(self,op,**fields):
        self.process.stdin.write(json.dumps(dict(op=op,**fields),ensure_ascii=False)+"\n")
        self.process.stdin.flush()
        return json.loads(self.process.stdout.readline())

    def close(self):
        self.native.db.close(); self.ref.db.close()
        self.process.stdin.close()
        if self.process.wait():raise RuntimeError("native replay failed")

    def check(self,label,q,got,wanted):
        self.counts[label]+=1
        if got!=wanted:self.diffs.append((label,q))

    def compare(self,label,row):
        q=row["id"]
        def read(store):
            question=store.one("SELECT status,sent_segments,send_started_at,answer_messages,context_plan,ack_state,ack_at FROM questions WHERE id=?",(q,))
            for key in ("answer_messages","context_plan"):
                if question[key]:question[key]=json.loads(question[key])
            keys=[f"delivery_pending:{q}",f"delivery_confirmed:{q}",f"delivery_retry:{q}",f"delivery_hold:{q}",f"send_ledger:{row['group_name']}",
                  f"sent_answer_receipts:{row['group_name']}:{q}"]
            return question,[store.get(k) for k in keys]
        self.check(label,q,read(self.native),read(self.ref))

    def scheduling(self):
        groups=[r["name"] for r in self.ref.all("SELECT name FROM groups")]
        # Prior section exercised only the native journal; the original outer send_due
        # also rotated its queue. Start this separate comparison from that same queue.
        self.native.put(queue.KEY,self.ref.get(queue.KEY,{}))
        qids=(51,56,142,168)
        config=SimpleNamespace(answer_delay_seconds=300)
        for step,status in enumerate(["SENT","ANSWERED","SENDING","READY","CLASSIFIED","IGNORED"]):
            for store in (self.ref,self.native):
                for i,q in enumerate(qids):
                    store.run("UPDATE questions SET status=?,ack_state=?,ack_at=? WHERE id=?",
                              (status,"DUE" if (i+step)%3==0 else "SENT",EPOCH-250+i,q))
                    store.put(f"review:{q}",bool((step+i)%5==4))
                    store.put(f"delivery_retry:{q}",dict(retry_at=EPOCH+((step+i)%3)*10))
            for moment,enabled in [(EPOCH,groups),(EPOCH+12,groups[::2]),(EPOCH+71,groups),(EPOCH,[])]:
                fields=dict(groups=enabled,delay=300,epoch=moment)
                for summary in (True,False):
                    actual=self.ipc("schedule",summary=summary,**fields)
                    ready,due=queue.schedule(self.ref,config,enabled,moment,summary_only=summary)
                    self.check("schedule",step,actual,[ready,due])
                self.check("next_job",step,self.ipc("next_job",**fields),queue.next_job(self.ref,config,enabled,moment))
                with patch("helpdesk.autopilot.delivery_queue.time.time",return_value=moment):
                    self.check("next_due",step,self.ipc("next_due",**fields),queue.next_due(self.ref,config,enabled))
                    if enabled:
                        self.ipc("yielded",group=enabled[0],interval=7,epoch=moment)
                        queue.yielded(self.ref,enabled[0],7)
                self.check("queue_state",step,self.native.get(queue.KEY),self.ref.get(queue.KEY))

    def run_journal(self,q,done,stop_at):
        group=self.ref.one("SELECT group_name FROM questions WHERE id=?",(q,))["group_name"]
        for store in (self.native,self.ref):
            store.run("UPDATE questions SET status=?,sent_segments=?,send_started_at=NULL WHERE id=?",("SENDING" if done else "ANSWERED",done,q))
            for key in ("delivery_pending","delivery_confirmed","delivery_retry","delivery_hold","interrupt"):
                store.run("DELETE FROM kv WHERE key=?",(f"{key}:{q}",))
            store.put(f"delivery_confirmed:{q}",done)
        row=self.ref.one("SELECT * FROM questions WHERE id=?",(q,))
        boundary=dict(version=4,tail=self.ref.all("SELECT side,kind,sender,fingerprint FROM messages WHERE question_id=? ORDER BY id DESC LIMIT 4",(q,))[::-1])
        service=DeliveryMixin()
        service.settings=SimpleNamespace(max_message_chars=1500,reply_prefix="＠{name} ",ack_text="收到",segment_interval_seconds=0)
        service.stop=Event();service.paused=lambda:False
        service._delivery_receipts=lambda *_:boundary
        service._recover_delivery=lambda *_:True
        def send(refrow,mode):
            pending=None
            def outbound(_group,text,submitting,before,*,posted=False,typed=None):
                nonlocal pending
                freeze=(refrow["status"]=="ANSWERED" and done==0 and not refrow["answer_messages"])
                frozen=None
                if freeze:
                    blocks=[(False,t) for t in segments.answer_messages(refrow,1500)]
                    frozen=segments.freeze_messages(blocks,"＠"+refrow["student"]+" ",1500)
                pending=self.ipc("prepare",row=refrow,kind="answer",text=text,before=before,posted=posted,freeze=frozen,epoch=EPOCH,at=STAMP.isoformat())
                self.compare("prepared",row)
                if mode=="prepared":raise StopHere
                typed()
                pending=self.ipc("typed",q=q,pending=pending)
                self.compare("typed",row)
                if mode=="typed":raise StopHere
                submitting()
                pending=self.ipc("submitting",q=q,pending=pending)
                self.compare("submitting",row)
                if mode=="submitting":raise StopHere
            service.store=self.ref
            service.send_text=outbound
            with ExitStack() as stack:
                stack.enter_context(patch("helpdesk.autopilot.delivery_queue.jobs",return_value={group:{"row":refrow,"kind":"answer"}}))
                stack.enter_context(patch("helpdesk.autopilot.delivery.time.time",return_value=EPOCH))
                stack.enter_context(patch("helpdesk.autopilot.delivery.now_iso",return_value=STAMP.isoformat()))
                dt=stack.enter_context(patch("helpdesk.autopilot.cursor.datetime"))
                dt.now.return_value=STAMP
                try:service.send_due(group)
                except StopHere:return
            if mode=="finish":
                body=segments.answer_messages(self.ref.one("SELECT answer,answer_messages FROM questions WHERE id=?",(q,)),1500)[done]
                self.ipc("confirm",row=refrow,kind="answer",text=body,at=STAMP.isoformat(),epoch=EPOCH)
                self.compare("confirmed",row)
        send(row,stop_at)
        self.ipc("reopen")
        path=self.ref.path
        self.ref.db.close(); self.ref=Store(path)
        self.compare("restart",row)
        again=self.ref.one("SELECT * FROM questions WHERE id=?",(q,))
        send(again,"finish")

    def settle(self,q,kind,evidence,age,missing_age=None):
        row=self.ref.one("SELECT * FROM questions WHERE id=?",(q,));group=row["group_name"]
        texts=segments.answer_messages(row,1500)
        text=texts[0] if kind=="answer" else "收到"
        pending=dict(kind=kind,index=0,text=text,before={},phase="submitting",composer_posted=True,at=EPOCH-age)
        if missing_age is not None:pending["absent_at"]=EPOCH-missing_age
        service=DeliveryMixin();service.store=self.ref
        def find(*_,detail):
            detail["after_anchor"]=evidence["after_anchor"];return evidence["observed"]
        service._find_sent=find
        service._reader_recorded=lambda *_:evidence["reader"]
        service._teacher_wrote_since=lambda *_:evidence["teacher"]
        for store in (self.ref,self.native):
            store.put(f"delivery_pending:{q}",pending)
        got=self.ipc("settle",q=q,pending=pending,epoch=EPOCH,**evidence)
        with patch("helpdesk.autopilot.delivery.time.time",return_value=EPOCH):
            try:
                verdict=service._settle_unknown(row,group,kind,text,pending,evidence["observed"])
                want={True:"Confirmed",False:"Retry",None:"SkipAck"}[verdict]
            except NavigationError:
                want="Wait"
        self.check("settle",q,got,want)
        self.compare("recovery_state",row)


def main(executable,data):
    with tempfile.TemporaryDirectory(prefix="rust-journal-replay-") as tmp:
        native=Path(tmp)/"native.db";ref=Path(tmp)/"python.db"
        with closing(sqlite3.connect((data/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)) as src:
            with closing(sqlite3.connect(native)) as copied:src.backup(copied)
        shutil.copyfile(native,ref)
        test=Comparison(executable,native,ref)
        try:
            for q,done in ((51,0),(56,28),(56,30),(142,0),(168,1)):
                for phase in ("prepared","typed","submitting"):test.run_journal(q,done,phase)
            for kind in ("ack","answer"):
                for observed,read,anchor,teacher,age,since in [
                    (True,False,False,False,3,None),(False,True,False,False,20,None),
                    (False,False,False,False,23,None),(False,False,False,False,50,15),
                    (False,False,False,False,50,20),(None,False,False,False,300,None),
                    (None,False,False,False,600,None),(None,False,True,False,601,None),
                    (None,False,True,True,601,None)]:
                    test.settle(56,kind,dict(observed=observed,reader=read,after_anchor=anchor,teacher=teacher),age,since)
            test.scheduling()
        finally:
            test.close()
    print(json.dumps(dict(checks=test.counts,differences=test.diffs),ensure_ascii=False))
    return int(bool(test.diffs))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("executable",type=Path);p.add_argument("data",type=Path)
    a=p.parse_args();raise SystemExit(main(a.executable,a.data))
