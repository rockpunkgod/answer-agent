"""Replay the recorded work order and original images through both grade stages with private caches."""
import argparse
from contextlib import closing
from collections import Counter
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
from helpdesk.autopilot import grading,config
from helpdesk.autopilot.store import Store
from helpdesk.autopilot.pipeline import PipelineMixin

def differences(a,b,path=''):
    if a==b:return []
    if type(a)!=type(b):return [path]
    if isinstance(a,dict):
        return [field for k in a.keys()|b.keys() for field in differences(a.get(k),b.get(k),path+'/'+k)]
    if isinstance(a,list) and len(a)==len(b):
        return [field for i,(x,y) in enumerate(zip(a,b)) for field in differences(x,y,path+'/'+str(i))]
    return [path]

def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('exe',type=Path);cli.add_argument('home',type=Path);cli.add_argument('internal',type=Path)
    cli.add_argument('--only',nargs='+',type=int);cli.add_argument('--rounds',type=int,default=3)
    cli.add_argument('--diffs',type=Path);args=cli.parse_args()
    def audit(name,arguments):
        if name=='socket.connect':raise AssertionError('grade replay is offline')
    sys.addaudithook(audit)
    def refuse(*args,**kw):raise AssertionError('offline grade called U2')
    bundle=config.bundle_dir()
    lib=next((args.internal/'onnxruntime').rglob('onnxruntime.dll'))
    models=next((args.internal/'rapidocr').rglob('PP-OCRv6_rec_small.onnx')).parent
    with TemporaryDirectory() as temporary:
        home=Path(temporary)/'formal';other=Path(temporary)/'rust'
        for p in (home,other):
            p.mkdir();shutil.copyfile(args.home/'config.json',p/'config.json')
            for folder in ('u2-grade','u2-margin'):
                if (args.home/folder).is_dir():shutil.copytree(args.home/folder,p/folder)
        copy_database(args.home/'autopilot.db',home/'autopilot.db')
        app=PipelineMixin();app.settings=config.load(home);app.store=Store(home/'autopilot.db')
        with closing(app.store.db),patch.object(config.Settings,'thumbs_dir',property(lambda _:args.home/'thumbs')),patch.object(grading,'credentials',return_value=''),patch.object(grading,'chat',refuse):
            tickets=[r for r in app.store.all("SELECT * FROM questions WHERE status!='SKIPPED' AND grading IS NOT NULL ORDER BY id") if not args.only or r['id'] in args.only]
            frozen=[(r['id'], app.question_payload(r)) for r in tickets]
            for n in range(args.rounds):
                counts=Counter();bad=[]
                with subprocess.Popen([args.exe,other,bundle,lib,models],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding='utf8') as rust:
                    for ticket,q in frozen:
                        if not q.get('image_catalog'):continue
                        rust.stdin.write(json.dumps(q,ensure_ascii=False)+'\n');rust.stdin.flush()
                        expected=json.loads(json.dumps(grading.grade(q,app.settings)));actual=json.loads(rust.stdout.readline())
                        counts['tickets']+=1;counts['pages']+=len(expected['images'])
                        counts['rows']+=sum(len(m.get('items',[])) for photo in expected['images'] for m in photo.get('materials',[]))
                        if expected!=actual:
                            bad.append(ticket);print('diff',ticket,differences(expected,actual)[:12],flush=True)
                            if args.diffs:
                                args.diffs.mkdir(exist_ok=True,parents=True)
                                (args.diffs/f'{ticket}.json').write_text(json.dumps([expected,actual],ensure_ascii=False),'utf8')
                        else:print('matched',ticket,len(expected['images']),flush=True)
                    rust.stdin.close()
                print(f'round {n+1}: {dict(counts)}; unequal {bad}; hosted calls 0',flush=True)
                assert counts['pages'] and not bad
if __name__=='__main__':main()
