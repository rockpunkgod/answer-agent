"""Compare native conversation assembly to the same point in the reference pipeline."""
import argparse, inspect, json, socket, subprocess, sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'rust/research'))
from record_contract import copy_database
from helpdesk.autopilot import config
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

class Captured(Exception):
    pass

def original(app,row):
    fn=PipelineMixin.question_payload
    lines,first=inspect.getsourcelines(fn)
    at=next(n for n,line in enumerate(lines,first) if line.strip()=='from .photo_fragments import restore_crops')
    captured={}
    def observe(frame,event,arg):
        if frame.f_code is not fn.__code__:
            return
        if event=='line' and frame.f_lineno==at:
            loc=frame.f_locals
            captured.update(parts=loc['parts'],history=loc['items'],pictures=loc['pictures'],
                            context=loc['context'],own_ids=sorted(loc['own_ids']))
            raise Captured
        return observe
    previous=sys.gettrace()
    try:
        sys.settrace(observe)
        app.question_payload(row)
    except Captured:
        return captured
    finally:
        sys.settrace(previous)
    raise AssertionError("missing reference observation point")

def differences(a,b,root=''):
    if type(a)!=type(b):return root+' type'
    if isinstance(a,dict):
        if a.keys()!=b.keys():return root+' keys '+repr(a.keys()^b.keys())
        for k in a:
            found=differences(a[k],b[k],root+'.'+k)
            if found:return found
    elif isinstance(a,list):
        if len(a)!=len(b):return root+f' lengths {len(a)}/{len(b)}'
        for i,(left,right) in enumerate(zip(a,b)):
            found=differences(left,right,root+f'[{i}]')
            if found:return found
    elif a!=b:return root+' value'
    return ''

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('exe',type=Path);p.add_argument('--db',type=Path,required=True)
    args=p.parse_args()
    with TemporaryDirectory() as name, patch.object(socket.socket,'connect',side_effect=RuntimeError('offline replay')):
        home=Path(name);copy_database(args.db,home/'autopilot.db')
        local=config.load(args.db.parent)
        (home/'config.json').write_text(json.dumps({k:getattr(local,k) for k in ('self_display_name','max_message_chars')}),encoding='utf8')
        app=PipelineMixin();app.settings=config.load(home);app.store=Store(home/'autopilot.db')
        try:
            questions=app.store.all("SELECT * FROM questions WHERE status<>'SKIPPED' ORDER BY id")
            for n in range(3):
                refs=[original(app,row) for row in questions]
                res=subprocess.run([args.exe,home],capture_output=True,encoding='utf8',input=''.join(
                    f"{row['id']}\n" for row in questions),check=True)
                candidates=[json.loads(line) for line in res.stdout.split('\n') if line]
                if len(candidates)!=len(refs):raise ValueError('Rust did not return all tickets')
                bad=[(row['id'],differences(ref,out)) for row,ref,out in zip(questions,refs,candidates) if ref!=out]
                if bad:raise ValueError(f'first differing paths: {bad[:12]}, total {len(bad)} tickets')
                quoted=sum(bool(p.get('quoted')) for q in refs for p in q['parts'])
                print(f'round {n+1}: {len(refs)} tickets, {sum(len(q["history"]) for q in refs)} earlier turns, {quoted} quoted parts, 0 differences',flush=True)
        finally:app.store.db.close()

if __name__=='__main__':
    main()
