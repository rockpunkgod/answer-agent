"""Check real failed writing inventories through the request builder, using cached originals and no transport."""
import json
import socket
import sys
import subprocess
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[3];sys.path[:0]=[str(ROOT),str(ROOT/"rust/research")]
from record_contract import copy_database
from helpdesk.autopilot import brain,config,writing_materials
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

class Captured(Exception):
    pass

def main():
    exe,home,internal=map(Path,sys.argv[1:4]);jobs=[];expected=[];evidence=[]
    with TemporaryDirectory() as temp,ExitStack() as checks:
        checks.enter_context(patch.object(socket.socket,"connect",side_effect=RuntimeError("offline")))
        db=Path(temp)/"db";copy_database(home/"autopilot.db",db)
        app=PipelineMixin();app.store=Store(db);checks.callback(app.store.db.close)
        app.settings=config.Settings(data_dir=home);model=brain.DeepSeek(app.settings)
        model._chat=lambda *a,**kw:(_ for _ in ()).throw(Captured())
        original=writing_materials.fallback_photos
        def intercept(question,task,text,side):
            result=original(question,task,text,side)
            jobs.append(dict(question=question,task=task,text=text,side=side))
            if isinstance(result,str):expected.append(result)
            else:expected.append([["image_url",sha256(p["image_url"]["url"].encode()).hexdigest()] if p["type"]=="image_url" else p for p in result])
            evidence.append((q,[p["text"] for p in result if p["type"]=="text" and p["text"].startswith("图") and p["text"][1:].isdigit()] if isinstance(result,list) else []))
            return result
        checks.enter_context(patch.object(writing_materials,"fallback_photos",side_effect=intercept))
        for q in (169,273,276):
            row=app.store.one("SELECT * FROM questions WHERE id=? AND status!='SKIPPED'",(q,))
            if not row:continue
            source=app.question_payload(row)
            source["search_result"]=json.loads(row.get("search_result") or "{}")
            actual=app.store.one("SELECT id FROM events WHERE question_id=? AND text LIKE '作文原图清点未完成%' LIMIT 1",(q,))
            if not actual:continue
            own={q,*source["context_plan"].get("source_question_ids",[])}
            ids=[p["id"] for p in source["image_catalog"] if p.get("question_id") in own and p.get("image_path") and Path(p["image_path"]).is_file()]
            source["context_plan"]["writing_inventory_fallback_ids"]=ids
            tasks=json.loads(row["plan"] or "[]")
            for i,t in enumerate(tasks,1):
                if t["type"] not in brain.WRITING or t.get("unit") or t.get("writing_sources") is None:continue
                try:model.answer(source,t["type"],t["targets"],t,(i,len(tasks)))
                except Captured:pass
    run=dict(runtime=str(next((internal/"onnxruntime").rglob("onnxruntime.dll"))),
             models=str(next((internal/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent),fallback=jobs)
    p=subprocess.run([exe],input=json.dumps(run,ensure_ascii=False).encode(),capture_output=True,check=True)
    assert json.loads(p.stdout)==expected and (276,["图1","图2","图3"]) in evidence
    print(json.dumps(dict(real_tasks=len(jobs),orders_and_bound_pages=evidence),ensure_ascii=False),flush=True)
if __name__=="__main__":main()

