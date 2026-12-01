"""Recheck saved writing inventories, real cold request bodies, and page-region task bindings."""
import copy
import hashlib
import json
import socket
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[3]
sys.path[:0]=[str(ROOT),str(ROOT/'rust/research')]
from record_contract import copy_database
from helpdesk.autopilot import config,search,writing_units as essays,writing_materials as materials
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

def h(value):return hashlib.sha256(value.encode()).hexdigest()
def normalize(raw):
    try:return essays.normalize(raw,[p['image'] for p in raw['images']])
    except ValueError as exc:return dict(error=str(exc))

def main():
    exe,home,internal=map(Path,sys.argv[1:4]);cfg=config.Settings(data_dir=home)
    caches={f.stem:json.loads(f.read_bytes()) for f in (home/'writing-inventory').glob('*.json')}
    jobs=[];bindings=[];wanted=[];rebound=[];orders=set();cold=set();content=[];sent=[];turns=[];teacher_turns=[]
    with TemporaryDirectory() as temp,patch.object(socket.socket,'connect',side_effect=RuntimeError('offline')):
        work=Path(temp);db=work/'db';copy_database(home/'autopilot.db',db)
        app=PipelineMixin();app.store=Store(db);app.settings=cfg
        for row in app.store.all("SELECT * FROM questions WHERE status!='SKIPPED' ORDER BY id"):
            q=row['id'];tasks=json.loads(row.get('plan') or '[]')
            if not any(t.get('type') in essays.KINDS for t in tasks):continue
            payload=app.question_payload(row);context=payload.get('context_plan') or {};word=essays.words(payload)
            original=copy.deepcopy(tasks)
            for t in original:t.pop('writing_history',None)
            bound=copy.deepcopy(original);req=[]
            get=essays.request_parts
            def capture(question):
                parts=get(question);req.extend(parts);return parts
            scope=context.get('scope') or 'new';links=context.get('source_question_ids') or []
            with patch.object(essays,'request_parts',side_effect=capture):
                materials.bind_writing_tasks(payload,bound,scope,links,set(essays.KINDS))
            bindings.append(dict(q=q,question=payload,tasks=original,requests=req,scope=scope,links=links))
            rebound.append(bound)
            if q in (232,240,244,262,286):
                for task in bound:
                    if task.get('writing_sources'):
                        turns.append(dict(q=q,task=task,question=payload,study=essays.material_study_request(payload),words=word))
                        teacher_turns.append(h(materials.writing_turn(payload,task)))
            if q in (124,200,203,232,240,244,262,286):
                for index,task in enumerate(tasks,1):
                    if not task.get('unit'):continue
                    pics={p['image_number']:p for p in payload['image_catalog']}
                    if any(n not in pics or not essays.source_photo(pics[n]) for n in task['images']):continue
                    instructions=essays.unit_instructions(task,(index,len(tasks)))
                    parts=essays.unit_content(payload,task,instructions,cfg.writing_image_side)
                    content.append(dict(q=q,question=payload,task=task,index=index,total=len(tasks),refs=search.task_references(payload,task)))
                    sent.append([h(json.dumps(p,ensure_ascii=False)) for p in parts])
            photos=[p for p in essays.current_photos(payload) if essays.source_photo(p)]
            if not photos:continue
            key=hashlib.sha256(json.dumps([essays.VERSION,'deepseek-reasoner',cfg.writing_image_side],ensure_ascii=False).encode())
            for p in photos:key.update(hashlib.sha256(Path(p['image_path']).read_bytes()).digest())
            raw=caches.get(key.hexdigest())
            if raw is None:continue
            for force in ([False,True] if (len(cold)<3 or q in (232,240,244)) and len(photos)<=8 else [False]):
                if force:cold.add(q)
                req=[];dir0=work/f'python-{q}' if force else home;dir0.mkdir(exist_ok=True)
                def ask(prompt,content,tokens):
                    if not force:raise AssertionError('cache unexpectedly asked for more material')
                    req.append([h(prompt),h(json.dumps(content,ensure_ascii=False)),tokens]);return copy.deepcopy(raw)
                try:units=essays.inventory(SimpleNamespace(settings=config.Settings(data_dir=dir0),inventory_writing=ask),photos,word)
                except AssertionError:continue
                result=copy.deepcopy(units);text=essays.missing_draft_request(units,word)
                planned=essays.units_to_tasks(result,word,q);orders.add(q)
                jobs.append(dict(q=q,pictures=photos,words=word,raw=raw,cold=force,dir=str(work/f'rust-{q}' if force else home)))
                wanted.append([units,req,text,result,planned])
        app.store.db.close()
        run=dict(runtime=str(next((internal/'onnxruntime').rglob('onnxruntime.dll'))),models=str(next((internal/'rapidocr').rglob('PP-OCRv6_rec_small.onnx')).parent),
                 side=cfg.writing_image_side,tokens=cfg.writing_inventory_max_tokens,responses=list(caches.values()),jobs=jobs,bind=bindings,content=content,turns=turns)
        p=subprocess.run([exe],input=json.dumps(run,ensure_ascii=False).encode(),capture_output=True)
        if p.returncode:raise RuntimeError(p.stderr.decode(errors='replace')[-450:])
    actual=json.loads(p.stdout);expected=[[normalize(r) for r in caches.values()],wanted,rebound,sent,teacher_turns]
    differences=[(k,i,[[],jobs,bindings,content,turns][k][i]['q'] if k else None,[j for j,(a,b) in enumerate(zip(x,y)) if a!=b] if isinstance(x,list) and isinstance(y,list) else []) for k,(answers,refs) in enumerate(zip(actual,expected,strict=True)) for i,(x,y) in enumerate(zip(answers,refs,strict=True)) if x!=y]
    print(json.dumps(dict(archived_responses=len(caches),retained_orders=len(orders),cold=sorted(cold),rebound=len(rebound),content_orders=[p['q'] for p in content],turn_orders=[p['q'] for p in turns],differences=differences[:15])),flush=True)
    assert caches and orders and cold and not differences

if __name__=='__main__':main()
