"""Rebuild photographed material, archived marking, and the targeted reading supplement without model transport."""
import copy
import json
import sqlite3
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import socket

ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT),str(ROOT/"rust/research")]
from record_contract import copy_database
from helpdesk.autopilot import checked_papers as cp,config,photo_fragments,reading_print
from helpdesk.autopilot.common import question_numbers
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

def main():
    exe,home,bundle=map(Path,sys.argv[1:4])
    with TemporaryDirectory() as temp,patch.object(socket.socket,"connect",side_effect=RuntimeError("offline")):
        db=Path(temp)/"snapshot.db";copy_database(home/"autopilot.db",db)
        app=PipelineMixin();app.store=Store(db);app.settings=config.Settings(data_dir=home)
        batches=[];expected=[]
        try:
            for row in app.store.all("SELECT * FROM questions WHERE status!='SKIPPED' ORDER BY id"):
                q=row["id"]
                with patch("helpdesk.autopilot.photo_fragments.restore_crops",side_effect=lambda *a:None):
                    payload=app.question_payload(row)
                # Preserve the exact stage before ink/label restoration for direct comparison.
                crops=[]
                def intercept(cat,ids,thumbs):
                    before=copy.deepcopy(cat);restore(cat,ids,thumbs);crops.append((before,list(ids),copy.deepcopy(cat)))
                restore=photo_fragments.restore_crops
                if any(not p.get("image_path") for p in payload["image_catalog"]):
                    with patch("helpdesk.autopilot.photo_fragments.restore_crops",side_effect=intercept):
                        payload=app.question_payload(row)
                cat=payload["image_catalog"]
                raw, own, restored=crops[0] if crops else (cat,[],cat)
                g=json.loads(row.get("grading") or "{}")
                entry=dict(q=q,catalog=raw,batch=own,question=payload,grade=g)
                supplement=[]
                if q in (280,281):
                    wanted=question_numbers(row["targets"]);entry["numbers"]=sorted(wanted)
                    for _ in range(3):
                        for missing in (True,False):
                            supplement.append(reading_print.supplement(restored,wanted,missing_stems_only=missing))
                batches.append(entry)
                expected.append(dict(catalog=restored,grade=cp.restore_grading(g,restored),plan=cp.photo_only_plan(payload),supplement=supplement))
        finally:app.store.db.close()
        cfg=config.bundle_dir()
        data=dict(bank=str(cfg/"verified_papers.json"),cloze=str(cfg/"cloze_transcripts.json"),thumbs=str(home/"thumbs"),
                  runtime=str(next((bundle/"onnxruntime").rglob("onnxruntime.dll"))),
                  models=str(next((bundle/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent),cases=batches)
        p=subprocess.run([exe],input=json.dumps(data,ensure_ascii=False).encode(),capture_output=True)
        if p.returncode:raise RuntimeError(p.stderr.decode(errors="replace")[-800:])
        trial=json.loads(p.stdout);errors=[];recovered=[];regraded=[];plans=[];supp={}
        for case,a,b in zip(batches,expected,trial,strict=True):
            q=case["q"]
            for k in a:
                    if json.loads(json.dumps(a[k],ensure_ascii=False))!=b[k]:errors.append((q,k))
            if case["catalog"]!=b["catalog"]:recovered.append(q)
            if case["grade"]!=b["grade"]:regraded.append(q)
            if b["plan"]:plans.append(q)
            if b["supplement"]:supp[q]=[len(s) for s in b["supplement"]]
        print(json.dumps(dict(tickets=len(expected),latest=batches[-1]["q"],fragment_batches=sum(bool(c["batch"]) for c in batches),
            restored=recovered,restored_grades=len(regraded),photo_only_plan=plans,supplement=supp,mismatch=errors[:15])),flush=True)
        assert not errors and 281 in supp
if __name__=="__main__":main()

