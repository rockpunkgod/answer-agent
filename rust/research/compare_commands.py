"""Compare real workbench commands on two independent snapshots. No worker or external effects."""
import argparse
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from compare_history import difference,native,reference
from record_contract import copy_database,digest


def post(port, path, body, origin=None):
    raw=json.dumps(body,ensure_ascii=False).encode("utf-8")
    headers={"Content-Type":"application/json"}
    if origin:
        headers["Origin"]=origin
    with closing(HTTPConnection("127.0.0.1",port,timeout=35)) as client:
        client.request("POST",path,raw,headers)
        response=client.getresponse()
        raw=response.read()
        if len(raw)!=int(response.getheader("Content-Length") or 0):
            raise ValueError("incorrect length for "+path)
        return {"status":response.status,"cors":response.getheader("Access-Control-Allow-Origin"),
                "data":json.loads(raw) if raw else None}


def commands(q,kind,answer,summary,u2,yd):
    subgroup="迁移隔离校验"
    yield "/api/group/add",{"name":subgroup}
    yield "/api/group/toggle",{"name":subgroup,"enabled":True}
    yield "/api/group/calibrate",{"name":subgroup,"skip_open":False}
    yield "/api/group/reset",{"name":subgroup,"skip_open":True}
    yield "/api/group/remove",{"name":subgroup}
    yield "/api/group/reset",{"name":subgroup}
    for value in (True,False):
        yield "/api/pause",{"paused":value}
    yield "/api/settings",{"changes":{"answer_delay_seconds":300.,"max_message_chars":"1500"}}
    yield "/api/settings",{"changes":{"u2_timeout_seconds":120,"max_message_chars":0}}
    for value in ("shadow-deepseek-key-1234",""):
        yield "/api/key",{"key":value}
    yield "/api/mail-key",{"key":"local-place holder"}
    yield "/api/mail-key",{"key":""}
    yield "/api/youdao-key",{"app_key":"abc"}
    yield "/api/youdao-key",{"app_key":"shadow-youdao","app_secret":"fixture"}
    yield "/api/u2-key",{"key":"tp-shadow-123"}
    if u2 and yd:
        yield "/api/balances/youdao-sync",{"apps":[sha256(b"shadow-youdao").hexdigest()],"total":yd["total"]}
        yield "/api/balances/u2-sync",{"account":sha256(b"tp-shadow-123").hexdigest(),
                                       "weekly_remaining":u2["total"],"weekly_total":u2["limit"]}
        yield "/api/balances/u2-sync",{"account":"other"}
        yield "/api/balances/refresh",{}
    yield "/api/youdao-key",{"clear":True}
    yield "/api/u2-key",{"key":""}
    yield "/api/remote/input",{}
    for suffix in ("take","heartbeat","release","pair-code","forget"):
        yield "/api/remote/"+suffix,{"id":"absent"}
    for action in ("check_photo_coverage","disclose_pending_reference"):
        yield "/api/question/action",{"id":q,"action":action}
    for action,extra in (("retry",{}),("regenerate",{}),("reclassify",{}),("set_kind",{"kind":kind}),
                         ("set_kind",{"kind":"无效"}),("answer_anyway",{}),("save_answer",{"answer":""}),
                         ("save_answer",{"answer":answer+"\n\n【汇总】"+(summary or "无")}),
                         ("mark_human",{"text":"隔离回放"}),("skip",{}),("mark_sent",{}),
                         ("confirm_segment",{}),("resend_segment",{}),("unknown",{})):
        yield "/api/question/action",{"id":q,"action":action,**extra}
    yield "/api/question/action",{"id":-1,"action":"retry"}
    yield "/api/archive/run",{}  # missing-directory precondition; archive is not started
    yield "/api/not-a-route",{}


def canonical(response,home,pid,exe,frozen):
    body=response["data"]
    if isinstance(body,dict) and "data_dir" in body:
        if (Path(body["data_dir"])!=home or Path(body["log_path"])!=home/"autopilot.log" or
            not Path(body["executable"]).samefile(exe) or body["frozen"]!=frozen):
            raise ValueError("incorrect response identity")
        body.update(data_dir="<verified-home>",log_path="<verified-log>",executable="<verified-exe>",frozen="<verified-build>")
    if isinstance(body,dict) and "service" in body:
        if body["service"]["pid"]!=pid:
            raise ValueError("incorrect process identity")
        body["service"]["pid"]="<verified-pid>"
    if isinstance(body,dict) and "code" in body and "expires" in body:
        code=body["code"]
        assert len(code)==6 and code.isascii() and code.isdigit()
        with closing(sqlite3.connect(home/"autopilot.db")) as db:
            pair=json.loads(db.execute("SELECT value FROM kv WHERE key='remote:pairing'").fetchone()[0])
        assert pair["hash"]==sha256(code.encode()).hexdigest() and pair["expires"]==body["expires"] and pair["tries"]==0
        body["code"]="<verified-independently-generated-code>"
    return response


def states(home,q,start):
    result={}
    with closing(sqlite3.connect(home/"autopilot.db")) as db:
        for label,sql,args in [("question","SELECT * FROM questions WHERE id=?",(q,)),
            ("groups","SELECT * FROM groups ORDER BY rowid",()),
            ("events","SELECT * FROM events WHERE id>? ORDER BY id",(start,))]:
            result[label]=db.execute(sql,args).fetchall()
        items={}
        for k,v in db.execute("SELECT key,value FROM kv WHERE key LIKE 'delivery%' OR key LIKE 'mail_notice:%' OR "
            "key LIKE 'balance:%' OR key LIKE 'remote:%' OR key LIKE 'calibrate:%' OR key IN ('paused',?)",
            (f"deadline_from:{q}",)):
            item=json.loads(v)
            if k=="remote:pairing":
                item["hash"]="<verified-code-hash>"
            items[k]=item
        result["kv"]=items
    for filename in ("config.json","deepseek.key","u2.key","mail.key","youdao.key"):
        f=home/filename
        result[filename]=(json.loads(f.read_bytes()) if filename in ("config.json","youdao.key") else
                          sha256(f.read_bytes()).hexdigest()) if f.is_file() else None
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("executable",type=Path)
    p.add_argument("--history-db",type=Path,required=True)
    p.add_argument("--rounds",type=int,default=3)
    o=p.parse_args()
    src=o.history_db.resolve()
    with TemporaryDirectory() as root:
        frozen=Path(root)/"frozen.db"
        copy_database(src,frozen)
        millis=int(time.time()*1000)
        rt={"millis":millis,"started_at":datetime.fromtimestamp(millis/1000).astimezone().isoformat(timespec="seconds"),"health":{}}
        settings=json.loads((src.parent/"config.json").read_bytes())
        settings.update(archive_repo_dir="")  # exercise the error without invoking an archive
        files=Path(root)/"files"
        files.mkdir()
        for f in [src.parent/"heartbeat",*src.parent.glob("usage-????-??.jsonl")]:
            if f.is_file():shutil.copy2(f,files/f.name)
        with closing(sqlite3.connect(frozen)) as db:
            q,kind,answer,summary=db.execute("SELECT id,kind,answer,summary FROM questions WHERE status='SENT' AND kind IS NOT NULL AND answer IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
            start=db.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
            receipts={k:json.loads(v).get("item") for k,v in db.execute("SELECT key,value FROM kv WHERE key IN ('balance:u2','balance:youdao')")}
        tasks=list(commands(q,kind,answer,summary,receipts.get("balance:u2"),receipts.get("balance:youdao")))
        baseline=None
        for round_no in range(1,o.rounds+1):
            proof=[]
            with TemporaryDirectory() as workspace:
                homes=[Path(workspace,s) for s in ("reference","native")]
                for home in homes:
                    home.mkdir()
                    copy_database(frozen,home/"autopilot.db")
                    (home/"config.json").write_text(json.dumps(settings),encoding="utf-8")
                    (home/"shadow-runtime.json").write_text(json.dumps(rt),encoding="utf-8")
                    for f in files.iterdir():
                        shutil.copy2(f,home/f.name)
                with patch.dict(os.environ,DEEPSEEK_API_KEY="",UNISOUND_API_KEY="",YOUDAO_ERASE_APP_KEY="",YOUDAO_ERASE_APP_SECRET=""),reference(homes[0]) as a,native(homes[1],o.executable.resolve()) as (b,pid):
                    for path,body in tasks:
                        responses=[canonical(post(port,path,body),home,i,exe,frozen_mode)
                                   for port,home,i,exe,frozen_mode in [(a,homes[0],os.getpid(),sys.executable,False),
                                                                      (b,homes[1],pid,o.executable,True)]]
                        if mismatch:=difference(*responses):
                            raise ValueError(f"Response {path} {body.get('action','')} {mismatch}")
                        state=[states(h,q,start) for h in homes]
                        if mismatch:=difference(*state):
                            raise ValueError(f"State {path} {body.get('action','')} {mismatch}")
                        proof.append(digest([responses[0],state[0]]))
            if baseline is not None and baseline!=proof:
                changed=[tasks[i][0] for i,(a,b) in enumerate(zip(baseline,proof)) if a!=b]
                raise ValueError(f"round results changed: {changed}")
            baseline=proof
            print(f"round {round_no}: {len(tasks)} matching commands, responses and disk states, ticket {q}; {digest(proof)}",flush=True)


if __name__=="__main__":
    main()
