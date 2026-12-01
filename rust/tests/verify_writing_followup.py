"""Replay a text-only revision request from a private business snapshot, using the earlier original as its oracle."""
import argparse
from contextlib import ExitStack, closing
from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/'rust/research')]
from record_contract import copy_database
from helpdesk.autopilot import brain, config
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

def ask(pipe, value):
    pipe.stdin.write(json.dumps(value,ensure_ascii=False)+'\n');pipe.stdin.flush()
    return json.loads(pipe.stdout.readline())

def check(home,original,internal,handoff,restore_original):
    (home/'writing-followup-shadow').touch()
    copy_database(original/'autopilot.db',home/'autopilot.db')
    shutil.copyfile(original/'config.json',home/'config.json')
    app=PipelineMixin();app.store=Store(home/'autopilot.db');app.settings=config.load(home)
    if restore_original:
        old=json.loads(restore_original.read_text('utf8'))
        with app.store.tx():
            app.store.run('update questions set answer=?,summary=?,answer_messages=? where id=291',(old['answer'],old['summary'],old['answer_messages']))
            app.store.run("update questions set status='ANSWERED' where id=292")
    bundle=config.bundle_dir();ort=next((internal/'onnxruntime').rglob('onnxruntime.dll'))
    models=next((internal/'rapidocr').rglob('PP-OCRv6_rec_small.onnx')).parent
    db=app.store
    before=db.one('select * from questions where id=285')
    prior=json.loads(before['plan'])[0]
    sources=[a for a in prior['writing_sources'] if a['role'] in ('draft','prompt')]
    assert {(s['role'],s['id']) for s in sources}=={('prompt',4494),('draft',4495)}
    for source in sources:
        image=db.one('select image_path,text from messages where id=? and question_id=285',(source['id'],))
        assert image and Path(image['image_path']).is_file() and source['span'][1]<=len(image['text'])
    with ExitStack() as stack:
        stack.enter_context(closing(db.db))
        stack.enter_context(patch.object(config.Settings,'thumbs_dir',property(lambda _:original/'thumbs')))
        for run in range(3):
            b=brain.DeepSeek(app.settings)
            with subprocess.Popen([handoff,home,original/'thumbs',bundle,ort,models],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding='utf8') as pipe:
                for ticket in (265,268,284,285,286,288,291,292):
                    row=db.one('select * from questions where id=?',(ticket,));q=app.question_payload(row)
                    stored=json.loads(row['plan']);ctx=json.loads(row['context_plan'] or '{}')
                    response=json.dumps(dict(needs_answer=True,type=row['kind'],targets=row['targets'],reason=row['reason'],context_missing=False,tasks=stored,scope=ctx.get('scope'),source_question_ids=ctx.get('source_question_ids',[]),coverage=ctx.get('coverage',[])),ensure_ascii=False)
                    calls=[]
                    def recorded(model,msgs,**opts):
                        calls.append([deepcopy(msgs),opts['timeout'],opts.get('purpose')]);return response
                    b._chat=recorded
                    official=b.classify(q);native=ask(pipe,dict(id=ticket,responses=[response,response]))
                    if native['calls']!=calls or not native['plan']:
                        import difflib
                        delta=list(difflib.unified_diff(json.dumps(calls,ensure_ascii=False,indent=2).splitlines(),json.dumps(native['calls'],ensure_ascii=False,indent=2).splitlines()))
                        print('classifier difference',ticket,'calls',len(calls),len(native['calls']),[line[:280] for line in delta if line.startswith(('+','-','@'))][:18],flush=True)
                        raise AssertionError((ticket,native['error']))
                    fixed=native['plan']
                    if ticket not in (291,292):
                        assert fixed==official,('changed control plan',ticket)
                        for i,t in enumerate(stored,1):
                            expected=b.conversation(q,t['type'],t['targets'],part=(i,len(stored)),task=dict(t))
                            output=ask(pipe,dict(id=ticket,task=t,index=i,total=len(stored),diagnostic=True))['messages']
                            assert output==expected,('changed control answer materials',ticket,i)
                        continue
                    assert fixed['context_plan']['scope']=='specific'
                    assert set(fixed['context_plan']['source_question_ids'])=={285,ticket}
                    t=fixed['tasks'][0]
                    assert t['writing_history']==[285] and [v for v in t['writing_sources'] if v['role'] in ('draft','prompt')]==sources
                    expected_pages={p['image_number'] for p in q['image_catalog'] if p['id'] in {4494,4495}}
                    assert len(expected_pages)==2 and set(t['images'])==expected_pages
                    formal=b.conversation(q,stored[0]['type'],stored[0]['targets'],part=(1,1),task=dict(stored[0]))
                    a=ask(pipe,dict(id=ticket,task=stored[0],diagnostic=True))['messages']
                    fresh=ask(pipe,dict(id=ticket,task=t,diagnostic=True))['messages']
                    assert a==fresh,(ticket,'resumed and fresh plan differ at handoff')
                    resumed=ask(pipe,dict(id=ticket,resume=True))
                    assert resumed['messages']==fresh and resumed['plan'][0]['writing_sources']==t['writing_sources']
                    assert resumed['context']['scope']=='specific' and set(resumed['context']['source_question_ids'])=={285,ticket}
                    earlier=before['answer']
                    assert not any(m['role']=='assistant' and earlier in str(m['content']) for m in formal)
                    assert any(m['role']=='assistant' and earlier in str(m['content']) for m in a),(ticket,'prior delivered feedback missing')
                    material=a[-1]['content']; material=material if isinstance(material,str) else '\n'.join(x.get('text','') for x in material)
                    assert 'Without thinking' in material and 'Minutes later' in material and 'flexible fingers' in material,(ticket,'prompt sentences or original handwriting missing')
                    leaked=[i for i,m in enumerate(a) if 'Gap Year Before College' in str(m['content'])]
                    assert not leaked,(ticket,'other prompt leaked from shared page',leaked)
                    assert q['parts'][-1]['text'] in material
                    print(f'round {run+1} ticket {ticket}: prior {prior["images"]} -> {sorted(expected_pages)}, exact source spans + two starts + draft + previous feedback + current request',flush=True)
                pipe.stdin.close()
            assert pipe.returncode==0
            print(f'round {run+1}: 6 independent controls equal, paid calls 0',flush=True)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('handoff',type=Path);p.add_argument('home',type=Path);p.add_argument('internal',type=Path);p.add_argument('--original-291',type=Path);args=p.parse_args()
    def offline(name,params):
        if name=='socket.connect':raise RuntimeError('external model disabled for this replay')
    sys.addaudithook(offline)
    with TemporaryDirectory() as d:check(Path(d),args.home,args.internal,args.handoff,args.original_291)
