"""Replay the actual teacher summaries, task plans, option requests and writing evidence."""
import argparse
from contextlib import closing
from copy import deepcopy
import itertools
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/"rust/research")]
from record_contract import copy_database
from helpdesk.autopilot import brain,choice_location,config,segments,writing_units as essays
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("exe",type=Path);p.add_argument("home",type=Path)
    args=p.parse_args()
    with TemporaryDirectory() as folder:
        db=Path(folder)/"autopilot.db";copy_database(args.home/"autopilot.db",db)
        app=PipelineMixin();app.store=Store(db);app.settings=config.load(args.home)
        records=[]
        with closing(app.store.db):
            for row in app.store.all("select * from questions where status!='SKIPPED' order by id"):
                q=app.question_payload(row)
                read=q.get("reading") or {};want=set(read.get("explain") or ());skip=set(read.get("skip") or ())
                kind=row["kind"] or "其他英语问题";targets=row.get("targets") or "全部"
                opts=read.get("writing");summary=row["summary"] or "";parts=q["parts"]
                plan=json.loads(row["plan"] or "[]");plan=plan.get("tasks",[]) if isinstance(plan,dict) else plan
                words=essays.words(q);images=[p["image_number"] for p in essays.current_photos(q) if p.get("image_number")]
                tasks=brain.clean_tasks(plan,kind,targets,lambda _: "",opts)
                case=dict(q=q,kind=kind,words=words,writing=opts,targets=targets,tasks=plan,summary=summary,
                          wanted=sorted(want),skip=sorted(skip),images=images,flagged=False)
                expected=dict(summary_items=[segments.summary_items(summary,scoped=a,grammar=b,alternatives=c) for a,b,c in itertools.product((False,True),repeat=3)],
                         choice=choice_location.decision(q),words=words,writing=essays.writing_intent(q),study=essays.material_study_request(q),
                         current_photos=[p["id"] for p in essays.current_photos(q)],route=brain.route(kind,words,opts),clean_tasks=tasks,
                         drop=brain.drop_numbers(deepcopy(tasks),skip),ensure=brain.ensure_numbers(deepcopy(tasks),want,kind,images),
                         place=brain.place_numbers(deepcopy(tasks),want,images),missing=brain.context_missing(q,False))
                records.append((row["id"],case,json.loads(json.dumps(expected))))
        for i in range(3):
            with subprocess.Popen([args.exe],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf-8",bufsize=1) as native:
                for qid,case,expected in records:
                    native.stdin.write(json.dumps(case,ensure_ascii=False)+"\n");native.stdin.flush()
                    value=json.loads(native.stdout.readline())
                    changed=[k for k in expected if value.get(k)!=expected[k]]
                    if changed:raise AssertionError(f"ticket {qid}; differing fields {changed}")
                native.stdin.close();assert native.wait()==0
            print(f"round {i+1}: {len(records)} real orders, 12 outputs (including all eight summary forms) match",flush=True)

if __name__=="__main__":main()
