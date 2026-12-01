"""Compare the actual complete ticket evidence passed to the planner, over three frozen rounds."""
from argparse import ArgumentParser
from contextlib import closing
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
from helpdesk.autopilot import config
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

def diff(a,b,path=""):
    if isinstance(a,dict) and isinstance(b,dict):
        for k in sorted(set(a)|set(b)):
            if k not in a or k not in b:return path+"/"+k+" absent"
            if a[k]!=b[k]:return diff(a[k],b[k],path+"/"+k)
    if isinstance(a,list) and isinstance(b,list):
        if len(a)!=len(b):return path+" length"
        for i,(x,y) in enumerate(zip(a,b)):
            if x!=y:return diff(x,y,path+f"/{i}")
    return path

def main():
    p=ArgumentParser(description=__doc__)
    p.add_argument("exe",type=Path);p.add_argument("home",type=Path);p.add_argument("internal",type=Path)
    args=p.parse_args()
    ort=next((args.internal/"onnxruntime").rglob("onnxruntime.dll"))
    models=next((args.internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent
    bank=config.bundle_dir()/"verified_papers.json";sheets=config.bundle_dir()/"cloze_transcripts.json"
    with TemporaryDirectory() as name:
        home=Path(name);copy_database(args.home/"autopilot.db",home/"autopilot.db")
        if (args.home/"config.json").is_file():shutil.copyfile(args.home/"config.json",home/"config.json")
        app=PipelineMixin();app.store=Store(home/"autopilot.db");app.settings=config.load(home)
        with closing(app.store.db),patch.object(config.Settings,"thumbs_dir",property(lambda self:args.home/"thumbs")):
            rows=app.store.all("select * from questions where status!='SKIPPED' order by id")
            for n in range(3):
                native=subprocess.Popen([args.exe,home,args.home/"thumbs",bank,sheets,ort,models],stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE,encoding="utf8",bufsize=1)
                try:
                    for row in rows:
                        native.stdin.write(f"{row['id']}\n");native.stdin.flush()
                        ref=json.loads(json.dumps(app.question_payload(row),ensure_ascii=False))
                        actual=json.loads(native.stdout.readline())
                        if ref!=actual:raise ValueError(f"question {row['id']}, first differing field {diff(ref,actual)}")
                    native.stdin.close()
                    if native.wait()!=0:raise RuntimeError("native worker evidence process failed")
                finally:
                    if native.poll() is None:native.kill();native.wait()
                print(f"round {n+1}: {len(rows)} complete ticket payloads match",flush=True)
if __name__=="__main__":main()
