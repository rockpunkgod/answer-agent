"""Compare the raw course instructions, turns and per-paper material at the answer boundary."""
import argparse
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/"rust/research")]
from record_contract import copy_database
from helpdesk.autopilot import brain,config
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()

def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("exe",type=Path);cli.add_argument("home",type=Path);cli.add_argument("internal",type=Path)
    cli.add_argument("--only",nargs="+",type=int);cli.add_argument("--rounds",type=int,default=3)
    cli.add_argument("--mismatch-dir",type=Path)
    cli.add_argument("--keep-going", action="store_true", help="check other real tasks after a mismatch")
    args=cli.parse_args()
    ort=next((args.internal/"onnxruntime").rglob("onnxruntime.dll"))
    models=next((args.internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent
    bundle=config.bundle_dir()
    def forbid(*args,**kw):raise AssertionError("shadow has no model transport")
    def audit(event,args):
        if event=="socket.connect":raise RuntimeError("shadow has no network")
    sys.addaudithook(audit)
    with TemporaryDirectory() as temp:
        home=Path(temp);copy_database(args.home/"autopilot.db",home/"autopilot.db")
        if (args.home/"config.json").is_file():shutil.copyfile(args.home/"config.json",home/"config.json")
        app=PipelineMixin();app.store=Store(home/"autopilot.db");app.settings=config.load(home)
        with closing(app.store.db),patch.object(config.Settings,"thumbs_dir",property(lambda self:args.home/"thumbs")),patch.object(brain.DeepSeek,"_chat",forbid):
            rows=[r for r in app.store.all("SELECT * FROM questions WHERE status!='SKIPPED' AND plan IS NOT NULL ORDER BY id") if not args.only or r["id"] in args.only]
            for run in range(args.rounds):
                requests=0;seen=0;mismatches=0;b=brain.DeepSeek(app.settings)
                with subprocess.Popen([args.exe,home,args.home/"thumbs",bundle,ort,models],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf8") as native:
                    def exchange(request):
                        native.stdin.write(json.dumps(request,ensure_ascii=False)+"\n");native.stdin.flush()
                        return json.loads(native.stdout.readline())
                    try:
                        for row in rows:
                            tasks=json.loads(row["plan"] or "[]")
                            if not isinstance(tasks,list):tasks=tasks.get("tasks") or []
                            if not tasks:continue
                            q=app.question_payload(row);seen+=1
                            for idx,task in enumerate(tasks,1):
                                req=dict(id=row["id"],index=idx,total=len(tasks),task=task)
                                expected=b.conversation(q,task["type"],task["targets"],task=deepcopy(task),part=(idx,len(tasks)))
                                actual=exchange(req)["hashes"]
                                if list(map(digest,expected))!=actual:
                                    detail=exchange({**req,"diagnostic":True})["messages"]
                                    if args.mismatch_dir:
                                        args.mismatch_dir.mkdir(parents=True,exist_ok=True)
                                        (args.mismatch_dir/f"{row['id']}-{idx}.json").write_text(json.dumps([expected,detail],ensure_ascii=False),"utf8")
                                    message=f"ticket {row['id']}, part {idx}/{len(tasks)}, {task['type']}, unequal turns {[i for i,(a,x) in enumerate(zip(map(digest,expected),actual)) if a!=x]}"
                                    if not args.keep_going:
                                        raise AssertionError(message)
                                    mismatches+=1
                                    print(message,flush=True)
                                    continue
                                requests+=1
                    finally:
                        native.stdin.close()
                print(f"round {run+1}: {seen} recorded cases, {requests} complete answer inputs equal, hosted requests 0",flush=True)
                if mismatches:
                    raise AssertionError(f"{mismatches} complete inputs differed")
if __name__=="__main__":main()
