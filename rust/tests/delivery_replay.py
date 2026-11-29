"""Compare the normal send_due entry point, including its real queue, journal, button sequence and events."""
import argparse
from collections import Counter, deque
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
from helpdesk.autopilot import vision
from helpdesk.autopilot.delivery import DeliveryMixin, NavigationError
from helpdesk.autopilot.segments import answer_messages
from helpdesk.autopilot.store import Store

STAMP=datetime.fromisoformat("2026-11-29T23:00:00+09:00")
EPOCH=STAMP.timestamp()


class FakePixelReader(DeliveryMixin):
    def __init__(self,store,v):
        self.store=store;self.v=v;self.actions=[];self.time=EPOCH;self.stop=Event()
        self.settings=SimpleNamespace(ack_text="收到",reply_prefix="＠{name} ",max_message_chars=1500,segment_interval_seconds=0,answer_delay_seconds=0)
        self.views=deque(v["views"]);self.recovery=deque(v["recovered"]);self.state=None
        self.window=SimpleNamespace(click=self.click,type_text=self.type)
    def paused(self):return self.v.get("paused",False)
    def _delivery_receipts(self,*_):self.actions.append("boundary");return self.v["before"]
    def _recover_delivery(self,*_):self.actions.append("recover");return self.recovery.popleft() if self.recovery else None
    def _find_sent(self,*_,detail=None):
        self.actions.append("find")
        if detail is not None:detail["after_anchor"]=self.v.get("after_anchor",False)
        return self.v.get("find")
    def open_group(self,*_):self.actions.append("open");return self.load_view()
    def capture(self):self.actions.append("capture");return self.load_view()
    def load_view(self):
        self.state=self.views.popleft() if self.views else "unknown"
        return SimpleNamespace(image=None),None
    def _check_delivery_group(self,*_):
        if self.state=="wrong_group":raise NavigationError("GROUP_CHANGED_DURING_DELIVERY:切换")
    def composer(self,*_):
        return SimpleNamespace(blank=self.state=="blank",enabled=self.state=="active",send="click_send")
    def click(self,_,where):self.actions.append(where);self.fail(where)
    def type(self,body):self.actions.append(["type",body]);self.fail("type")
    def fail(self,where):
        if self.v.get("fail")==where:raise NavigationError("replay interrupted")
    def sleep(self,seconds):self.time+=seconds
    def run(self,group):
        with ExitStack() as stack:
            for name,func in [("time.time",lambda:self.time),("time.monotonic",lambda:self.time),("time.sleep",self.sleep),
                              ("now_iso",lambda:STAMP.isoformat())]:
                stack.enter_context(patch("helpdesk.autopilot.delivery."+name,side_effect=func))
            dt=stack.enter_context(patch("helpdesk.autopilot.cursor.datetime"));dt.now.return_value=STAMP
            stack.enter_context(patch.object(vision,"inspect_composer",side_effect=self.composer))
            stack.enter_context(patch.object(vision,"editor_point",return_value="focus"))
            stack.enter_context(patch("helpdesk.autopilot.store.now_iso",return_value=STAMP.isoformat()))
            try:self.send_due(group);err=None
            except NavigationError as e:err=str(e)
        return dict(trace=self.actions,error=err)
    @staticmethod
    def is_ours(*a):
        from helpdesk.autopilot.reader import ReaderMixin
        return ReaderMixin.is_ours(*a)


def contents(store,group,q,after):
    row=store.one("SELECT * FROM questions WHERE id=?",(q,))
    for key in ["context_plan","answer_messages"]:
        if row[key]:row[key]=json.loads(row[key])
    history=store.all("SELECT level,text,question_id,group_name FROM events WHERE id>? ORDER BY id",(after,))
    keys=["delivery_queue_v1",f"send_ledger:{group}",f"sent_answer_receipts:{group}:{q}"]
    keys+= [f"{k}:{q}" for k in ("delivery_confirmed","delivery_pending","interrupt","delivery_retry","deadline_from","delivered_before","photo_coverage")]
    return [row,history,[store.get(k) for k in keys]]


def suite(snapshot,exe,tmp):
    scenarios=[
        (51,0,"manual_ack"),(51,0,"ack_send"),(51,0,"ack_draft"),(51,0,"ack_lost"),(51,0,"paused"),
        (56,28,"send"),(56,30,"uncertain"),(56,30,"recover"),(56,30,"interrupted"),(56,30,"reclick"),
        (142,0,"send"),(142,0,"wrong_group"),(142,0,"human_draft"),(142,0,"click_lost"),
        (168,1,"send"),(168,1,"missing_click"),(168,1,"takeover"),(168,16,"send")]
    counts=Counter(); differences=[]
    for idx,(q,done,mode) in enumerate(scenarios):
        native=tmp/("n"+str(idx)+".db");ref=tmp/("p"+str(idx)+".db")
        shutil.copyfile(snapshot,native);shutil.copyfile(snapshot,ref)
        initial=Store(ref)
        try:
            row=initial.one("SELECT * FROM questions WHERE id=?",(q,));group=row["group_name"]
            body=answer_messages(row,1500)[done]
            ack=mode.startswith("ack") or mode=="manual_ack"
            if ack:body="＠"+row["student"]+" 收到"
            tail=initial.all("SELECT kind,side,sender,fingerprint FROM messages WHERE question_id=? ORDER BY id DESC LIMIT 4",(q,))[::-1]
            if mode=="manual_ack":tail.append(dict(side="right",kind="text",fingerprint=vision.text_key(body)))
            before=dict(version=4,tail=tail)
        finally:initial.db.close()
        v=dict(group=group,at=STAMP.isoformat(),epoch=EPOCH,before=before,views=["blank","blank","active"],
               recovered=[True],paused=(mode=="paused"))
        if mode in ("ack_draft","human_draft"):v["views"]=["active"]
        if mode=="wrong_group":v["views"]=["blank","wrong_group"]
        if mode in ("ack_lost","click_lost"):v["fail"]="click_send"
        if mode=="uncertain":v["recovered"]=[None]
        if mode=="reclick":v["recovered"]=[False,True];v["views"]=["active","active"]
        if mode=="missing_click":v["recovered"]=[False,True];v["views"]=["blank","blank","blank","active"]
        if mode=="takeover":v["recovered"]=[True]
        pstore=Store(ref);nstore=Store(native)
        try:
            for store in [pstore,nstore]:
                store.run("UPDATE questions SET status='SKIPPED' WHERE group_name=? AND (status IN ('ANSWERED','SENDING') OR ack_state='DUE')",(group,))
                store.run("UPDATE questions SET status=?,sent_segments=?,ack_state=?,ack_at=?,send_started_at=NULL WHERE id=?",
                          ("READY" if ack else ("SENDING" if done else "ANSWERED"),done,"DUE" if ack else "SENT",EPOCH-300,q))
                store.put("delivery_queue_v1",{})
                for key in ["review","delivery_retry","delivery_pending","delivery_hold","interrupt"]:store.run("DELETE FROM kv WHERE key=?",(f"{key}:{q}",))
                store.put(f"delivery_confirmed:{q}",done)
                if mode=="interrupted":store.put(f"interrupt:{q}",True)
                if mode in ("recover","reclick","missing_click","takeover"):
                    store.put(f"delivery_pending:{q}",dict(kind="answer",index=done,text=body,before=before,
                              phase="submitting" if mode=="recover" else "prepared",composer_posted=True,at=EPOCH-60))
            after=pstore.one("SELECT MAX(id) as n FROM events")["n"]
            wanted=FakePixelReader(pstore,v).run(group)
            p=subprocess.run([exe,native],input=json.dumps(v,ensure_ascii=False)+"\n",capture_output=True,text=True,encoding="utf-8",check=True)
            got=json.loads(p.stdout)
            counts[mode]+=1
            if wanted!=got:differences.append((q,mode,"actions" if wanted["trace"]!=got["trace"] else "result"))
            a,b=contents(pstore,group,q,after),contents(nstore,group,q,after)
            for category,first,second in zip(["question","events","ledger"],a,b):
                if first!=second:differences.append((q,mode,category))
        finally:pstore.db.close();nstore.db.close()
        native.unlink();ref.unlink()
    return dict(scenarios=sum(counts.values()),differences=differences)


def main(args):
    with tempfile.TemporaryDirectory(prefix="rust-send-due-") as folder:
        tmp=Path(folder);snapshot=tmp/"original.db"
        with closing(sqlite3.connect((args.data/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)) as src,closing(sqlite3.connect(snapshot)) as dst:
            src.backup(dst)
        result=suite(snapshot,args.executable,tmp)
    print(json.dumps(result,ensure_ascii=False));return int(bool(result["differences"]))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("executable",type=Path);p.add_argument("data",type=Path)
    raise SystemExit(main(p.parse_args()))
