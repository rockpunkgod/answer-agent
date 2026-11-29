"""Replay real archived orders into fresh local Git repos using the stored pain summaries as model receipts."""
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
from unittest.mock import patch
from record_contract import copy_database,digest,config
from helpdesk.autopilot import archive,store,usage


def archived_inputs(cfg):
    repo=Path(cfg["archive_repo_dir"])
    items=json.loads((repo/"index.json").read_bytes())["items"]
    singles=[];multiple=[]
    for item in items:
        side=json.loads((repo/item["file"]).with_suffix(".json").read_bytes())
        (multiple if len(side["occurrences"])>1 else singles).append(side)
    select=lambda rows,n:[rows[i*len(rows)//n] for i in range(min(n,len(rows)))]
    selected=select(singles,8)+select(multiple,6)
    occ={r["id"]:r["pain"] for side in selected for r in side["occurrences"]}
    return occ,[m for side in selected for m in side.get("merged",[])]


def files(repo):
    return {p.relative_to(repo).as_posix():sha256(p.read_bytes()).hexdigest() for p in repo.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(repo).parts}


def setup(h,cfg,frozen):
    h.mkdir()
    shutil.copyfile(frozen,h/"autopilot.db")
    (h/"archive-shadow-only").touch()
    c=dict(cfg,archive_repo_dir=str(h/"archive"),archive_remote="",archive_push=False,archive_include_images=False)
    (h/"config.json").write_text(json.dumps(c,ensure_ascii=False),encoding="utf-8")
    return config.load(h)


def main():
    p=argparse.ArgumentParser();p.add_argument("exe",type=Path);p.add_argument("--history-db",required=True,type=Path);p.add_argument("--rounds",type=int,default=3)
    opts=p.parse_args()
    src=opts.history_db.resolve()
    cfg=json.loads((src.parent/"config.json").read_bytes())
    pain,merged=archived_inputs(cfg)
    env=dict(GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM="1",GIT_AUTHOR_NAME="Offline replay",GIT_AUTHOR_EMAIL="replay@example.invalid",
             GIT_COMMITTER_NAME="Offline replay",GIT_COMMITTER_EMAIL="replay@example.invalid",GIT_TERMINAL_PROMPT="0")
    with TemporaryDirectory() as tmp,patch.dict(os.environ,env):
        root=Path(tmp);db=root/"frozen.db";copy_database(src,db)
        mode=",".join("?" for _ in pain)
        with closing(sqlite3.connect(db)) as con:
            last=con.execute("SELECT MAX(id) FROM questions").fetchone()[0]
            con.execute("UPDATE questions SET status='SKIPPED' WHERE status IN ('SENT','HUMAN') AND id NOT IN ("+mode+")",tuple(pain))
            con.execute("DELETE FROM kv WHERE key IN ('archive:last_id','archive:last_run','activity:archive')")
            con.commit()
        results=[]
        for n in range(opts.rounds):
            a,b=root/f"ref-{n}",root/f"native-{n}"
            reference=setup(a,cfg,db);setup(b,cfg,db)
            receipts={};calls=[]
            class Brain:
                settings=reference
                def _chat(self,model,messages,purpose=None,**kwargs):
                    name=purpose or "pain_points";q=usage._question_id.get() or 0;text=messages[1]["content"];prompt=messages[0]["content"]
                    key=sha256(f"{name}\0{q}\0{prompt}\0{text}".encode()).hexdigest();calls.append(key)
                    if name=="pain_points":
                        v=pain[q]
                    else:
                        ids=[int(r[1]) for r in re.finditer(r"(?m)^#(\d+)",text)]
                        # Project the real archived groupings onto the asks in this request.
                        used=set();gs=[]
                        for prior in merged:
                            members=[i for i in prior.get("ids",[]) if i in ids and i not in used]
                            if members:gs.append(dict(pain=prior["pain"],ids=members));used.update(members)
                        for i in ids:
                            if i not in used:gs.append(dict(pain=pain[i]["pain_point"] or "学生未说明具体卡点",ids=[i]))
                        v={"groups":gs}
                    receipts[key]=v
                    return json.dumps(v,ensure_ascii=False)
            st=store.Store(a/"autopilot.db")
            expected=archive.run(reference,st,Brain(),manual=True)
            again=archive.run(reference,st,Brain(),manual=True)
            st.db.close()
            (b/"receipts.json").write_text(json.dumps(receipts,ensure_ascii=False),encoding="utf8")
            subprocess.run([str(opts.exe.resolve()),str(b)],check=True,timeout=300)
            data=json.loads((b/"verified.json").read_bytes())
            if data["used"]!=calls:raise AssertionError(("request input differs",len(calls),len(data["used"]),[i for i,(x,y) in enumerate(zip(calls,data["used"])) if x!=y][:8]))
            for key,val in (("result",expected),("again",again)):
                actual=data[key]
                assert {k:v for k,v in actual.items() if k!="at"}=={k:v for k,v in val.items() if k!="at"}
            original,native=files(a/"archive"),files(b/"archive")
            aliases=0
            for rel in original.keys() & native.keys():
                if not rel.endswith(".json") or rel=="index.json":continue
                before=json.loads((a/"archive"/rel).read_bytes());after=json.loads((b/"archive"/rel).read_bytes())
                if cfg.get("archive_anonymize",True):
                    assert after["entry"]["student"]==after["occurrences"][0]["who"]
                    if before["entry"]["student"]!=after["entry"]["student"]:aliases+=1
                    before["entry"]["student"]=after["entry"]["student"]
                    assert before==after, "sidecar changed beyond its student alias"
                    raw=json.dumps(before,ensure_ascii=False,indent=1).replace("\n",os.linesep).encode()
                    assert sha256(raw).hexdigest()==native[rel]
                    original[rel]=native[rel]
            diff=[k for k in original.keys()|native.keys() if original.get(k)!=native.get(k)]
            if diff:
                # Report file types and structural location only. Never print student data.
                safe=[]
                for k in sorted(diff)[:6]:
                    if k not in original or k not in native:safe.append((Path(k).suffix,"missing"));continue
                    raw1=(a/"archive"/k).read_bytes();raw2=(b/"archive"/k).read_bytes()
                    boundary=next((i for i,(u,v) in enumerate(zip(raw1,raw2)) if u!=v),min(len(raw1),len(raw2)))
                    safe.append((Path(k).suffix,raw1[:boundary].count(b'\n')+1,len(raw1),len(raw2)))
                raise AssertionError(("file diffs",len(diff),safe))
            result={"through":last,"orders":expected["count"],"distinct":len(json.loads((b/"archive/index.json").read_bytes())["items"]),
                    "files":len(native),"archived_model_requests":len(calls),"git_local_commits":subprocess.check_output(["git","-C",str(b/"archive"),"rev-list","--count","HEAD"]).decode().strip(),
                    "rerun_orders":again["count"],"sidecars_newly_anonymized":aliases,"digest":digest(native)}
            results.append(result)
        assert all(v==results[0] for v in results)
        print(json.dumps(dict(rounds=len(results),**results[0])))
if __name__=="__main__":main()
