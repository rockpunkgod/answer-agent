"""Offline comparison of persisted original-question searches, public lookup inputs and request journals."""
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from helpdesk.autopilot import keyword_search,search,zyb_search,zyb_search_journal as journal,zyb_question_parser as parser

def h(data):return hashlib.sha256(data).hexdigest()
def check(exe,jobs,expected,keys):
    proc=subprocess.run([exe],input=b''.join((json.dumps(j,ensure_ascii=False)+'\n').encode() for j in jobs),capture_output=True)
    if proc.returncode:raise RuntimeError(proc.stderr.decode(errors='replace')[-600:])
    results=[json.loads(line) for line in proc.stdout.splitlines()]
    return [(keys[i],[k for k in exp if exp[k]!=act.get(k)] if isinstance(exp,dict) else None) for i,(exp,act) in enumerate(zip(expected,results,strict=True)) if exp!=act]

def main():
    exe,home=map(Path,sys.argv[1:3]);jobs=[];expect=[];keys=[];types={}
    def add(key,job,result):
        jobs.append(job);expect.append(result);keys.append(key);types[job['action']]=types.get(job['action'],0)+1
    cache=home/'zyb-search';images={};uploads={}; by_digest={}
    for f in sorted((*cache.glob('*.response.json'),*cache.glob('*.degraded.json'))):
        data=json.loads(f.read_bytes());d=data['decoded'];count=data['summary']['matchCount']
        h0=data['metadata']['imageSha256'];by_digest[h0]=f
        hints=zyb_search._question_texts(d) if count else []
        full=parser.question_candidates(d) if count else [];parser.validate_candidates(full)
        add(f.name[-21:],dict(action='project',path=str(f)),dict(status='QUESTION_HINTS' if hints else 'MATCH_NO_TEXT' if count else 'NO_MATCH',match_count=count,
            subject=str(data['summary'].get('subject') or '')[:40],question_hints=hints,question_candidates=full,answer_keys=parser.answer_keys(d,full),
            answer_analyses=parser.answer_analyses(d,full),response_sha256=h(json.dumps(data,ensure_ascii=False,sort_keys=True).encode())))
    db=sqlite3.connect((home/'autopilot.db').as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
    readings={p['original_sha256']:p.get('text','') for f in (home/'print-text').glob('*.json') if (p:=json.loads(f.read_bytes())).get('original_sha256')}
    question_parts={}
    for row in db.execute("select id,question_id,kind,role,text,image_path,quote from messages where question_id is not null order by id"):
        p=dict(row);question_parts.setdefault(p['question_id'],[]).append(p)
        if p['kind']!='image' or not p['image_path']:continue
        file=Path(p['image_path'])
        if file.is_file():
            raw=file.read_bytes();digest=h(raw)
            if digest not in images:
                images[digest]=str(file)
                try:uploads[h(zyb_search.fit_for_upload(raw))]=str(file)
                except (OSError,ValueError):pass
            if p['text']:
                second=readings.get(digest,'')
                if not second:continue
                school,tags,title,phrase=keyword_search.keywords(p['text'],second)
                add(f"keyword-{p['id']}",dict(action='keywords',raw=p['text'],second=second),[school,tags,title,phrase,keyword_search.search_query(title,phrase,school)])
    db.close()
    for q,parts in question_parts.items():
        photos=[dict(p,image_number=i+1) for i,p in enumerate([p for p in parts if p['kind']=='image'])]
        if not photos:continue
        payload=dict(parts=parts,image_catalog=photos)
        for wanted in [[],[1]]:
            add(f"revision-{q}",dict(action='revision',question=payload,wanted=wanted),search.keyword_budget_revision(payload,wanted))
        add(f"links-{q}",dict(action='links',parts=parts),keyword_search.candidate_links(parts))
    with tempfile.TemporaryDirectory() as tmp:
        for i,(digest,f) in enumerate((x for x in by_digest.items() if x[0] in uploads)):
            dest=Path(tmp)/str(i);dest.mkdir()
            path=uploads[digest];prefix=h(('zyb:14.53.0:'+digest).encode())
            marker=cache/(prefix+'.intent.json');response=cache/(prefix+'.response.json')
            if not marker.exists() or f!=response:continue
            old=json.loads(marker.read_bytes())
            if old['state']!='FINISHED':continue
            # Include paid upstream responses exactly as stored. The sender replays the saved envelope.
            if i%3==0:
                shutil.copyfile(response,dest/response.name);shutil.copyfile(marker,dest/marker.name)
                proof=dict(journal=str((dest/marker.name).resolve()),response_sha256=old['response_sha256'],reused=True,state='FINISHED')
                add(f"cached-{i}",dict(action='once',path=path,dir=str(dest),cached_only=True),proof)
            elif i%3==1:
                add(f"miss-{i}",dict(action='once',path=path,dir=str(dest),cached_only=True),dict(error='ZYB_RESULT_NOT_CACHED'))
            else:
                data=json.loads(response.read_bytes())
                proof=dict(journal=str((dest/marker.name).resolve()),response_sha256=h(json.dumps(data,ensure_ascii=False,sort_keys=True).encode()),reused=False,state='FINISHED')
                add(f"cold-{i}",dict(action='once',path=path,dir=str(dest),cached_only=False,receipt=str(response)),proof)
                add(f"again-{i}",dict(action='once',path=path,dir=str(dest),cached_only=True),dict(proof,reused=True))
        with patch.object(socket.socket,'connect',side_effect=RuntimeError('offline')):errors=check(exe,jobs,expect,keys)
    print(json.dumps(dict(totals=types,differences=len(errors),examples=errors[:12]),ensure_ascii=False),flush=True)
    assert not errors

if __name__=='__main__':main()
