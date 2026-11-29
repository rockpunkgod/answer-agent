"""Stop at the hosted provider boundary and compare exact planning requests and replayed plans."""
from copy import deepcopy
from pathlib import Path
import argparse,json,os,shutil,subprocess,sys
from contextlib import closing
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/"rust/research"),str(ROOT/"rust/tests")]
from record_contract import copy_database
from verify_worker_payload import diff
from helpdesk.autopilot import config,brain
from helpdesk.autopilot.store import Store
from helpdesk.autopilot.pipeline import PipelineMixin

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("exe",type=Path);p.add_argument("home",type=Path);p.add_argument("internal",type=Path)
    p.add_argument("--only",nargs="+",type=int)
    args=p.parse_args()
    ort=next((args.internal/"onnxruntime").rglob("onnxruntime.dll"))
    models=next((args.internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent
    bank=config.bundle_dir()/"verified_papers.json";sheets=config.bundle_dir()/"cloze_transcripts.json"
    with TemporaryDirectory() as name:
        home=Path(name);copy_database(args.home/"autopilot.db",home/"autopilot.db")
        if (args.home/"config.json").is_file():shutil.copyfile(args.home/"config.json",home/"config.json")
        app=PipelineMixin();app.store=Store(home/"autopilot.db");app.settings=config.load(home)
        with closing(app.store.db),patch.object(config.Settings,"thumbs_dir",property(lambda self:args.home/"thumbs")):
            rs=[r for r in app.store.all("select * from questions where status!='SKIPPED' order by id") if not args.only or r["id"] in args.only]
            for run in range(3):
                b=brain.DeepSeek(app.settings);total=0;deterministic=0;second=0
                with subprocess.Popen([args.exe,home,args.home/"thumbs",bank,sheets,ort,models],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf8",bufsize=1) as native:
                    for row in rs:
                        q=app.question_payload(row); calls=[]
                        # Reapply the route fields that actually survived persistence. These are
                        # post-normalization plans. They are not original raw provider receipts.
                        old=json.loads(row["plan"] or "[]") or []
                        if not isinstance(old,list):old=old.get("tasks",[])
                        context=json.loads(row["context_plan"] or "{}") or {}
                        raw=dict(needs_answer=row["status"]!="IGNORED",type=row["kind"],targets=row["targets"],
                                 reason=row["reason"],context_missing=False,tasks=old,scope=context.get("scope"),
                                 source_question_ids=context.get("source_question_ids",[]),coverage=context.get("coverage",[]))
                        responses=[json.dumps(raw,ensure_ascii=False)]*2
                        def chat(model,messages,**kw):
                            assert kw["json_mode"] and model==app.settings.classify_model
                            calls.append([deepcopy(messages),kw["timeout"],kw.get("purpose")])
                            return responses[len(calls)-1]
                        b._chat=chat;expected=b.classify(q)
                        native.stdin.write(json.dumps(dict(id=row["id"],responses=responses),ensure_ascii=False)+"\n");native.stdin.flush()
                        actual=json.loads(native.stdout.readline())
                        if actual["calls"]!=calls:raise AssertionError(f"ticket {row['id']}, request mismatch: "+diff(calls,actual["calls"]))
                        if actual["plan"]!=expected:raise AssertionError(f"ticket {row['id']}, result mismatch: "+diff(expected,actual["plan"]))
                        total+=len(calls);deterministic+=not calls;second+=len(calls)==2
                    native.stdin.close();assert native.wait()==0
                print(f"round {run+1}: {len(rs)} tickets, {total} exact prepared requests including {second} batch rechecks; {deterministic} locally resolved plans; hosted requests 0",flush=True)
if __name__=="__main__":main()
