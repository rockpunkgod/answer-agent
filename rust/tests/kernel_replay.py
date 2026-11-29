"""Run the window scheduler and post-delivery writing recovery on private SQLite copies and a private Win32 window."""
import argparse
from contextlib import closing, ExitStack
from datetime import datetime
import json
import logging
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
from unittest.mock import patch

from PIL import Image
from reader_replay import Compare, Reader, Store, config, vision
from window_replay import PrivateWindow
from helpdesk.autopilot import remote, writing_followup as follow, writing_units as writing, scheduler
from helpdesk.autopilot.agent import Agent


def writing_replay(c, root, data, at, epoch):
    root.mkdir()
    (root/"test-owned").touch()
    paths = [root/"py.db", root/"autopilot.db"]
    with closing(sqlite3.connect((data/"autopilot.db").resolve().as_uri()+"?mode=ro", uri=True)) as live:
        with closing(sqlite3.connect(paths[0])) as baseline:
            live.backup(baseline)
            with closing(sqlite3.connect(paths[1])) as target:
                baseline.backup(target)
    py = Store(paths[0])
    rs = Store(paths[1])
    try:
        question = lambda i: py.one("SELECT * FROM questions WHERE id=?", (i,))
        photo = lambda i: py.one("SELECT * FROM messages WHERE id=?", (i,))
        fs = config.load()
        fs.writing_vision = True
        req = dict(dir=str(root), at=at, epoch=epoch, settings=dict(writing_vision=True))
        for qid, start, end in [(56,24,36), (124,0,9)]:
            row = question(qid)
            unit = next(u for u in follow.saved_units(row) if u["kind"] == "读后续写")
            for position in [start, start+2, end]:
                for store in [py,rs]:
                    store.run("UPDATE questions SET sent_segments=? WHERE id=?", (position, qid))
                c.check("writing.sent_receipts", follow.delivered_essay(py,row,unit),
                        c.call("delivered", **req, id=qid, unit=unit), [qid,position])
        for kind, pairs in [("应用文",[(908,909),(1642,1643),(1847,1846)]),
                            ("读后续写",[(849,814),(1272,1273),(1847,1840)])]:
            for p, target in pairs:
                for _, d in pairs:
                    prompt, draft = photo(p)["text"], photo(d)
                    expected = [writing.same_essay(kind,prompt,draft["text"],None),
                                follow.draft_page(kind,prompt,draft,None)]
                    assert expected[1] == (d == target)
                    c.check("writing.page_pair", expected, c.call("same",**req,kind=kind,prompt=p,draft=d),[p,d])
        for store in [py,rs]:
            store.run("UPDATE messages SET question_id=124 WHERE id=1847")
        for n in range(2):
            row = question(124)
            expected = follow.queue_known_repair(py,row,json.loads(row["context_plan"]),fs)
            if not n: assert isinstance(expected,int)
            c.check("writing.known",expected,c.call("known",**req,id=124),n)
            if expected:
                q = "SELECT * FROM questions WHERE id=?"
                def frozen(store):
                    values=store.one(q,(expected,))
                    for key in ("plan","context_plan"): values[key]=json.loads(values[key])
                    return values
                c.check("writing.child",frozen(py),frozen(rs),124)
        row=question(79)
        for n in range(3):
            if n==1:
                for store in [py,rs]:
                    store.run("DELETE FROM kv WHERE key='supplement_of:82'")
                    store.run("UPDATE messages SET question_id=79 WHERE id IN (1272,1273)")
            photos = [1272,1273,1272,1840] if n==1 else [1272,1273]
            expected = follow.queue_unchecked(py,row,photos,row["ack_at"])
            passed = c.call("unchecked",**req,id=79,wanted=photos,acked=row["ack_at"])
            if n==1: assert expected[1] == [1272,1273]
            c.check("writing.unchecked",expected,passed,n)
            key = "writing_unchecked_job:79"
            c.check("writing.restart",py.get(key),rs.get(key),n)
        sql="SELECT id,question_id FROM messages WHERE id IN (1272,1273,1847) ORDER BY id"
        c.check("writing.owners",py.all(sql),rs.all(sql))
    finally:
        py.db.close()
        rs.db.close()


def kernel_replay(c, root, at, epoch):
    root.mkdir()
    (root/"test-owned").touch()
    st = config.load()
    st.groups=["测试","测试1群"]
    st.test_mode=False
    st.writing_vision=False
    st.archive_enabled=False
    st.local_intent_enabled=False
    st.duty_hours=""
    st.answer_delay_seconds=10
    st.ack_deadline_minutes=15
    st.answer_deadline_minutes=60
    cfg={k:getattr(st,k) for k in ["groups","test_mode","answer_delay_seconds","ack_deadline_minutes","answer_deadline_minutes","writing_vision","local_intent_enabled","archive_enabled","duty_hours","poll_seconds"]}
    (root/"config.json").write_text(json.dumps(cfg,ensure_ascii=False),encoding="utf-8")
    stores=[Store(root/"py.db"),Store(root/"autopilot.db")]
    py,rs=stores
    worker=object.__new__(Agent)
    worker.settings=st
    worker.store=py
    worker._tasks={}
    worker.wake=Event()
    worker.off_duty=False
    req=dict(dir=str(root),at=at,epoch=epoch)
    def both(sql,params=()):
        for store in stores:store.run(sql,params)
    def kv(key,v):
        for store in stores:store.put(key,v)
    def events():
        sql="SELECT level,text,question_id,group_name FROM events ORDER BY id"
        return tuple(store.all(sql) for store in stores)
    def op(k,**v):return c.call(k,**dict(req,**v))
    try:
        for g in st.groups:
            both("INSERT OR REPLACE INTO groups(name,enabled) VALUES(?,1)",(g,))
        for manual,when in [(True,0),(False,0),(False,3),(False,1000),(False,2000)]:
            kv("paused", manual)
            if when==3:
                kv("remote:takeover", dict(device="replay", name="隔离设备", seen=epoch, input=epoch, since=epoch))
            with patch.object(remote.time,"time",return_value=epoch+when):
                expected=worker.paused() or None
            c.check("kernel.pause",expected,op("paused",epoch=epoch+when),when)
            c.check("kernel.takeover",py.get("remote:takeover"),rs.get("remote:takeover"),when)
            c.check("kernel.pause_events",*events(),when)
        prepared = datetime.fromtimestamp(epoch-7200).astimezone().isoformat(timespec="seconds")
        both("INSERT INTO questions(id,group_name,student,status,ack_state,created_at,updated_at) VALUES(51,?,?, 'READY','PENDING',?,?)",
             (st.groups[0],"隔离回放",prepared,epoch-7200))
        for n in range(2):
            with patch.object(scheduler.time,"time",return_value=epoch+31*n):
                worker.watch_deadlines()
            op("deadline",epoch=epoch+31*n)
            c.check("kernel.deadlines",py.get("late:51"),rs.get("late:51"),n)
            c.check("kernel.deadline_events",*events(),n)
        row=py.one("SELECT * FROM questions WHERE id=51")
        for n,reason in enumerate(["GROUP_CHANGED_BEFORE_SEND","EDITOR_NOT_EMPTY","EDITOR_NOT_EMPTY","GROUP_CHANGED_BEFORE_SEND"]+["WECOM_WINDOW_NOT_FOUND"]*5):
            with patch.object(scheduler.time,"time",return_value=epoch+n):
                worker._send_failed(row,RuntimeError(reason))
            op("send_failure",id=51,error=reason,epoch=epoch+n)
            c.check("kernel.send_backoff",py.get("delivery_retry:51"),rs.get("delivery_retry:51"),n)
            c.check("kernel.send_events",*events(),n)
        for n,(turn,status,duty,urgent,calibrate) in enumerate([(0,"READY",True,None,False),(35,"NEEDS_CONTEXT",True,None,False),
            (36,"NEEDS_CONTEXT",True,True,False),(37,"NEEDS_CONTEXT",False,None,False),(38,"SENT",False,None,False),
            (39,"SENT",False,None,True),(40,"READY",True,None,False),(75,"READY",True,None,False)]):
            both("UPDATE questions SET status=? WHERE id=51",(status,))
            if n>=6:both("DELETE FROM kv WHERE key='delivery_retry:51'")
            both("DELETE FROM kv WHERE key LIKE 'calibrate:%'")
            if calibrate:kv("calibrate:"+st.groups[1], {"skip_open":False})
            worker.off_duty=not duty
            fields=dict(groups=st.groups,on=duty,epoch=epoch+turn)
            with patch.object(scheduler.time,"time",return_value=epoch+turn):
                if urgent:
                    worker.notify(st.groups[1],"角标",True)
                    fields.update(note="角标",urgent=True,group=st.groups[1])
                worker.update_tasks()
                task=worker.pick_task()
            c.check("kernel.fair_order",task.name if task else None,op("plan",**fields),n)
        kv("paused",True)
        c.check("kernel.heartbeat",True,op("paused_run"))
        c.check("kernel.idle_reason","已暂停",rs.get("activity:window")["what"])
        c.check("kernel.start",True,bool(rs.one("SELECT 1 FROM events WHERE text='工作进程已启动'")))
    finally:
        for store in stores:store.db.close()


def private_reader(c, root, frames, bundle):
    sys.path.insert(0,str(frames.parent))
    from scope import GROUPS
    # Identify which configured title matches the archived screenshot before choosing its visible messages.
    file=next(iter(sorted(frames.glob("*.png"))))
    image=Image.open(file).convert("RGB")
    layout=vision.detect_layout(image)
    locator=Reader(); locator.settings=config.load()
    title=vision.read_title(image,layout)
    group=next(g for g in GROUPS if locator.title_matches(title,g))
    root.mkdir()
    (root/"test-owned").touch()
    settings=dict(local_intent_enabled=False,writing_vision=False,archive_enabled=False,groups=[group],read_cursor_mode="active",
                  wecom_cache_root=str(root/"empty-cache"))
    py,rs=Store(root/"py.db"),Store(root/"autopilot.db")
    try:
        for store in [py,rs]:
            store.run("INSERT OR IGNORE INTO groups(name,enabled) VALUES(?,1)",(group,))
            store.put("calibrate:"+group, {"skip_open":False})
        reader=Reader()
        reader.store=py
        reader.settings=config.load()
        visible=[m for m in vision.parse_chat(image,layout,previous_cursor=True) if not m.cut]
        reader._calibrate(group,visible,{"skip_open":False})
        expected=py.all("SELECT side,sender,kind,fingerprint,role FROM messages ORDER BY id")
        with PrivateWindow(image) as win:
            got=c.call("private_group",dir=str(root),group=group,settings=settings,handle=win.handle,
                       dll=str(bundle/"onnxruntime/capi/onnxruntime.dll"),models=str(bundle/"rapidocr/models"))
            c.check("private.read_group_twice",expected,got["messages"],file.stem[-10:])
            c.check("private.cursor",4,got["boundary"]["version"])
            c.check("private.old_rows",len(expected),len(got["messages"]))
            c.check("private.questions",0,rs.one("SELECT COUNT(*) n FROM questions")["n"])
            c.check("private.scroll",True,any(x[0]==0x20a for x in win.messages))
            c.check("private.keys_or_clicks",[],[x[0] for x in win.messages if x[0] in [0x201,0x202,0x203,0x100,0x101,0x102]])
    finally:
        py.db.close()
        rs.db.close()


def main(a):
    epoch=1795800000.0
    at=datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")
    logging.disable(logging.WARNING)
    with tempfile.TemporaryDirectory(prefix="answer-rust-window-kernel-") as tmp,subprocess.Popen(
        [a.exe],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8") as child:
        c=Compare(child)
        work=Path(tmp)
        try:
            with patch("time.time",return_value=epoch),patch("helpdesk.autopilot.store.now_iso",return_value=at):
                writing_replay(c,work/"writing",a.data,at,epoch)
            kernel_replay(c,work/"kernel",at,epoch)
            if a.frames and a.bundle:private_reader(c,work/"private",a.frames,a.bundle)
        finally:
            child.stdin.close()
            child.wait()
        print(json.dumps(dict(counts=c.count,differences=c.diff,cases=c.ids)))
        return bool(c.diff) or child.returncode
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("exe",type=Path)
    p.add_argument("data",type=Path)
    p.add_argument("--frames",type=Path)
    p.add_argument("--bundle",type=Path)
    raise SystemExit(main(p.parse_args()))

