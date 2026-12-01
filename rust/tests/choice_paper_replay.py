"""Compare original-paper packets to the incumbent reader. Uses only local OCR and previously retained papers."""
import argparse
from collections import Counter
from contextlib import closing
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import choice_visual as visual, config, grading, paper_context
from helpdesk.autopilot.common import question_numbers


def strip_parts(parts):
    if parts is None:return None
    return [p.get("text") if p["type"]=="text" else hashlib.sha256(p["image_url"]["url"].encode()).hexdigest() for p in parts]


def plan(case):
    folders=[*case.glob("verified-test-*/test/autopilot.db"),*case.glob("tiles-test-*/test/autopilot.db"),*case.glob("joint-test-*/test/autopilot.db")]
    if not folders:raise FileNotFoundError(str(case))
    dbpath=folders[0]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        db.row_factory=sqlite3.Row
        row=db.execute("SELECT * FROM questions ORDER BY id LIMIT 1").fetchone()
        parts=[dict(m,image_number=n) for n,m in enumerate(db.execute("SELECT * FROM messages WHERE question_id=? AND kind='image' ORDER BY id",(row["id"],)),1)]
        assert all(Path(p["image_path"]).is_file() for p in parts)
        return dict(image_catalog=parts),json.loads(row["plan"]),dbpath.parent


def main(a):
    counts=Counter();miss=[];positives=Counter()
    with tempfile.TemporaryDirectory(prefix="aa-rust-choice-") as tmp,subprocess.Popen([a.exe,a.bundle/"onnxruntime/capi/onnxruntime.dll",a.bundle/"rapidocr/models"],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8") as proc:
        def call(op,**kw):
            proc.stdin.write(json.dumps(dict(op=op,**kw),ensure_ascii=False)+"\n");proc.stdin.flush()
            return json.loads(proc.stdout.readline())
        def check(name,expected,got,case):
            counts[name]+=1
            if expected!=got:
                miss.append((name,case))
                if a.diagnostic:
                    print(json.dumps([name,case,str(expected)[:1000],str(got)[:1000]],ensure_ascii=True),file=sys.stderr)
        try:
            for code in a.papers:
                payload,tasks,store=plan(a.exams/code)
                for task in tasks:
                    ident=[code,task["type"]]
                    wanted=sorted(question_numbers(task.get("targets","")))
                    req=dict(payload=payload,task=task,wanted=wanted)
                    expected=copy.deepcopy(task)
                    visual.scope_reading_pages(payload["image_catalog"],expected)
                    check("scope",expected,call("scope",**req),ident)
                    py=Path(tmp)/(code+"-py");rs=Path(tmp)/(code+"-rs")
                    for d in [py,rs]:
                        d.mkdir(exist_ok=True);(d/"test-owned").touch()
                    settings=config.load();settings.data_dir=py;settings.u2_enabled=True
                    # Feed the same archived four descriptions to both transports. For B the stored response
                    # contains formatted route claims; rebuild the four input fields and re-check the physical lines.
                    files=list((store/"u2-grade").glob("figure-*.json"))
                    archive=next((json.loads(f.read_bytes())["options"] for f in files if "options" in json.loads(f.read_bytes())),None)
                    if code=="B":
                        archive={k:dict(start="South Georgia",first="右" if k in "AB" else "左",path="依据原卷箭头比较四条路径",loop="开放" if k in "CD" else "闭合") for k in "ABCD"}
                    for direct in ([True,False] if task["type"]=="阅读理解" else [False]):
                        calls=[];warn=[];pages={} if direct else None
                        def saved(_,msgs,*,attempts,effort,timeout):
                            calls.append([effort,attempts,strip_parts(msgs[0]["content"])])
                            return json.dumps(archive)
                        with patch.object(grading,"credentials",return_value="offline" if archive else ""),patch.object(grading,"chat",side_effect=saved):
                            note=visual.notes(payload,task,settings,warn.append,original_pages=pages)
                        rust=call("notes",**req,reply=archive,dir=str(rs),model=settings.u2_model,direct=direct)
                        check("notes",note,rust["text"],[*ident,direct]);check("warnings",warn,rust["warn"],ident)
                        check("u2.request",calls,rust["calls"],ident);check("selection",[[k,v] for k,v in (pages or {}).items()],rust["pages"],ident)
                        positives["accepted_blank_lines"]+=note.count(" ____ ")
                        positives["four_figure_reads"]+=len(calls)
                        positives["traced_options"]+=note.count("原图连线核实")
                        if pages:
                            expect=strip_parts(visual.page_content(payload,pages,"原文"))
                            got=call("pages",payload=payload,pages=list(pages.items()),figures=None,gap=False)
                            check("whole_page_and_tiles",expect,got,ident)
                            positives["whole_pages"]+=len(pages)
                            positives["checked_tiles"]+=sum("印刷选项" in x for x in expect)
            with closing(sqlite3.connect(a.database.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                db.row_factory=sqlite3.Row
                for mid,first in [(3064,"Both types of tasks can be hard."),(3541,"Later, she becomes a supportive friend."),(3872,"Spacing delivers a fairly different signal."),(3926,"Spacing delivers a fairly different signal.")]:
                    photo=dict(db.execute("SELECT * FROM messages WHERE id=?",(mid,)).fetchone())
                    for opt in (first,"No option on this exercise matches this sentence."):
                        expected=paper_context.split_gap_passage(photo,opt)
                        got=call("gap",photo=photo,first=opt)
                        check("split_gap_passage",expected,got,mid)
                        positives["positive_panels"]+=bool(expected)
        finally:
            proc.stdin.close()
            proc.wait()
    print(json.dumps(dict(counts=counts,positives=positives,mismatch=miss)))
    return bool(miss) or proc.returncode


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for key in ["exe","bundle","exams","database"]:p.add_argument(key,type=Path)
    p.add_argument("--papers",default="ABCEF");p.add_argument("--diagnostic",action="store_true")
    raise SystemExit(main(p.parse_args()))

