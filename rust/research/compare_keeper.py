"""Replay local health receipts and inject timed failures into both keeper state machines; no host process actions."""
import argparse
from collections import deque
from contextlib import ExitStack,closing
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from record_contract import config,copy_database,digest
from helpdesk.autopilot import keeper,store


def receipts(path,pattern):
    data=deque(maxlen=60)
    with path.open(encoding="utf-8",errors="replace") as stream:
        for line in stream:
            m=pattern.search(line)
            if m:data.append("ok" if int(m[1])==200 else "hung")
    if not data:raise ValueError("missing local health receipts")
    return data


def main():
    p=argparse.ArgumentParser();p.add_argument("exe",type=Path);p.add_argument("--history-db",required=True,type=Path);p.add_argument("--rounds",type=int,default=3)
    o=p.parse_args();src=o.history_db.resolve()
    search=receipts(src.parent/"search-service.log",re.compile(r'GET /healthz[^"]*" (\d{3})'))
    ollama=receipts(src.parent/"ollama-service.log",re.compile(r'\|\s*(\d{3})\s*\|.*"\/api\/tags"'))
    pairs=[(s,m,"",30) for s,m in zip(search,ollama)]
    injected=[("other","ok","",30),("other","ok","",30),("ok","other","",30),
              ("down","down","",30),("hung","hung","",10),("hung","hung","",30),("hung","hung","",30),("hung","hung","",30),
              ("down","down","ollama",30),("down","down","",10),("down","down","",30),("down","down","",30),
              ("down","down","",30),("down","down","",301),("ok","ok","",30),("ok","ok","",30)]
    rows=[];at=1900000000
    for s,m,fail,delta in pairs+injected:
        at+=delta;rows.append(dict(search=s,ollama=m,fail=fail,at=at))
    archived_config=json.loads((src.parent/"config.json").read_bytes())
    archived_config.update(keep_services=True,zyb_enabled=True,local_intent_enabled=True,semantic_review_enabled=True,
                           local_model_url="http://127.0.0.1:11434")
    hashes=[]
    with TemporaryDirectory() as temp:
        root=Path(temp);frozen=root/"db";copy_database(src,frozen)
        with closing(sqlite3.connect(frozen)) as db:
            last=db.execute("SELECT MAX(id) FROM events").fetchone()[0]
        def result(home,actions):
            with closing(sqlite3.connect(home/"autopilot.db")) as db:
                events=[(lvl,txt.replace(str(home),"[home]")) for lvl,txt in db.execute("SELECT level,text FROM events WHERE id>? ORDER BY id",(last,))]
            return dict(actions=actions,events=events)
        for i in range(o.rounds):
            a,b=root/f"ref-{i}",root/f"native-{i}"
            for h in (a,b):
                h.mkdir();shutil.copyfile(frozen,h/"autopilot.db")
                (h/"keeper-shadow-only").touch();(h/"ticks.json").write_text(json.dumps(rows),encoding="utf8")
                (h/"config.json").write_text(json.dumps(archived_config),encoding="utf8")
            settings=config.load(a);st=store.Store(a/"autopilot.db");k=keeper.Keeper(SimpleNamespace(settings=settings,store=st),None)
            steps=[]; counter=0; row={}
            def dep(name,label):
                class Service:
                    def __init__(self,settings):
                        self.name=name;self.label=label;self.port=12001 if name=="search" else 12002;self.pattern=name;self.owners=()
                    def wanted(self):return True
                    def check(self):steps.append("check "+name);return row[name]
                    def learn(self,_):steps.append("learn "+name)
                    def command(self,_):
                        steps.append("launch "+name)
                        if row["fail"]==name:raise RuntimeError("isolated launch failure")
                        return "shadow-"+name+"-script"
                return Service
            def launch(cmd,path):
                nonlocal counter
                counter+=1;return 10000+counter
            with ExitStack() as stack:
                for name,fn in (("Search",dep("search","搜题服务")),("Ollama",dep("ollama","本地模型服务（Ollama）")),
                                ("processes",lambda pattern:(steps.append("terminate "+pattern) or [])),
                                ("port_owner",lambda port:None),("kill",lambda pids:None),("launch",launch)):
                    stack.enter_context(patch.object(keeper,name,fn))
                for row in rows:k.tick(now=row["at"])
            st.db.close()
            subprocess.run([str(o.exe.resolve()),str(b)],check=True,timeout=30)
            ref=result(a,steps);native=result(b,json.loads((b/"sequence.json").read_bytes()))
            if native!=ref:raise AssertionError([k for k in native if ref[k]!=native[k]])
            hashes.append(digest(ref))
    assert len(set(hashes))==1
    print(json.dumps(dict(rounds=len(hashes),archived_receipts=len(pairs)*2,injected_steps=len(injected),operations=len(steps),events=len(ref["events"]),sha256=hashes[0])))
if __name__=="__main__":main()
