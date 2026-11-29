"""Compare redacted mail and durable retry state on real warnings with a local receipt collector."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from record_contract import config, copy_database, digest
from helpdesk.autopilot import notify, store


def normalized(o,home):
    if isinstance(o,str):return o.replace(str(home),"[home]")
    if isinstance(o,list) or isinstance(o,tuple):return [normalized(a,home) for a in o]
    if isinstance(o,dict):return {k:normalized(v,home) for k,v in o.items()}
    return o


def main():
    p=argparse.ArgumentParser()
    p.add_argument("executable",type=Path)
    p.add_argument("--history-db",type=Path,required=True)
    p.add_argument("--rounds",type=int,default=3)
    opts=p.parse_args()
    src=opts.history_db.resolve()
    with TemporaryDirectory() as tmp:
        root=Path(tmp)
        frozen=root/"frozen.db";copy_database(src,frozen)
        with closing(sqlite3.connect(frozen)) as db:
            db.row_factory=sqlite3.Row
            events=list(db.execute("SELECT * FROM events WHERE level IN ('WARN','ERROR') ORDER BY id"))
            q=db.execute("SELECT MAX(id) FROM questions").fetchone()[0]
            start=db.execute("SELECT MIN(id) FROM events").fetchone()[0]-1
        cfg=json.loads((src.parent/"config.json").read_text(encoding="utf-8"))
        cfg.update(mail_address="teacher@example.invalid",mail_smtp_host="mail.example.invalid",mail_notice_enabled=True,mail_min_level="WARN")
        items=[];groups=set()
        for r in events:
            cat=notify.classify(r["level"],r["text"])
            if not cat["level"]:continue
            m=re.search(r"#(\d+)",r["text"] or "")
            items.append(dict(event=r["id"],at=r["at"],raw_level=r["level"],level=cat["level"],label=cat["label"],question=r["question_id"] or (int(m[1]) if m else None),queued=1900000000.))
            groups.add(cat["code"])
        batches=[items[i:i+24] for i in range(0,len(items),24)]
        steps=[[1900000000+i,result] for i,result in [(0,"ok"),(31,"err"),(32,"ok"),(61,"err"),(121,"ok"),(182,"ok")]]
        stable=[]
        log=root/"log"
        if (src.parent/"autopilot.log").is_file():shutil.copyfile(src.parent/"autopilot.log",log)
        for i in range(opts.rounds):
            homes=[root/f"reference-{i}",root/f"native-{i}"]
            for h in homes:
                h.mkdir();shutil.copyfile(frozen,h/"autopilot.db")
                if log.exists():shutil.copyfile(log,h/"autopilot.log")
                (h/"mail-shadow-only").touch()
                (h/"config.json").write_text(json.dumps(cfg,ensure_ascii=False),encoding="utf-8")
                (h/"mail.key").write_text("isolated-placeholder",encoding="utf-8")
                with closing(sqlite3.connect(h/"autopilot.db")) as db:
                    db.execute("DELETE FROM kv WHERE key LIKE 'mail_notice:%'")
                    db.execute("INSERT INTO kv(key,value) VALUES('mail_notice:event',?)",(json.dumps(start),));db.commit()
            a,b=homes
            store_a=store.Store(a/"autopilot.db");c=config.load(a)
            notifier=notify.Notifier(SimpleNamespace(store=store_a,settings=c),None)
            with patch.object(notify,"build_id",return_value="shadow-build"),patch.object(notify,"explain",return_value="isolated delivery failure"):
                reference={"batches":[notify.compose(c,store_a,batch) for batch in batches],"ticks":[]}
                for when,result in steps:
                    captured=[]
                    def capture(_,sub,body):
                        captured.append([sub,body])
                        if result=="err":raise RuntimeError("isolated delivery failure")
                    with patch.object(notify,"send",side_effect=capture):
                        count=notifier.tick(now=when)
                    reference["ticks"].append(dict(count=count,captures=captured,state={k:store_a.get("mail_notice:"+k) for k in ("event","quiet","error","pending")}))
            store_a.db.close()
            fixture=b/"fixture.json"
            fixture.write_text(json.dumps(dict(batches=batches,steps=steps),ensure_ascii=False),encoding="utf-8")
            subprocess.run([str(opts.executable.resolve()),str(fixture)],check=True,timeout=300)
            native=json.loads((b/"mail-results.json").read_text(encoding="utf-8"))
            ra,rb=normalized(reference,a),normalized(native,b)
            for group in ("batches","ticks"):
                for n,(x,y) in enumerate(zip(ra[group],rb[group],strict=True)):
                    if x!=y:
                        if group=="batches":
                            diffs=[j for j,(u,v) in enumerate(zip(x[1].splitlines(),y[1].splitlines())) if u!=v][:8]
                            raise AssertionError((group,n,"body line offsets",diffs))
                        raise AssertionError((group,n,[k for k in x if x[k]!=y[k]]))
            stable.append(digest(ra))
        if len(set(stable))!=1:raise AssertionError("rounds differ")
        print(json.dumps(dict(rounds=len(stable),through=q,alerts=len(items),batches=len(batches),categories=len(groups),queue_steps=len(steps),sha256=stable[0])))


if __name__=="__main__":main()
