"""Compare every UTF-8 byte up to request serialization, without opening a provider connection."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'rust/research'))
from record_contract import copy_database
from helpdesk.autopilot import brain, config
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store


def compare(exe,payloads,bundle,round_id):
    ds=brain.DeepSeek(None)
    system=brain.CLASSIFY_PROMPT.format(types='\n'.join(f'   - {k}：{v}' for k,v in brain.TYPE_HINTS.items()))
    count=0
    with subprocess.Popen([exe,bundle/'verified_papers.json'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                          encoding='utf-8',bufsize=1) as native:
        try:
            for q in payloads:
                for grouped in (False,True,True):
                    text=ds.material(q,order_batches=ds._order_planning_batches if grouped else None)
                    wire=json.dumps({'model':'deepseek-chat','messages':[{'role':'system','content':system},
                                  {'role':'user','content':text}],'stream':False,'response_format':{'type':'json_object'}},
                                  ensure_ascii=False).encode()
                    native.stdin.write(json.dumps({'question':q,'grouped':grouped},ensure_ascii=False)+'\n')
                    native.stdin.flush()
                    line=native.stdout.readline()
                    if not line:
                        raise RuntimeError(f"no Rust response at ticket {q['id']}")
                    result=json.loads(line)
                    if result['text']!=text:
                        i=next((n for n,(a,b) in enumerate(zip(result['text'],text)) if a!=b),
                               min(len(text),len(result['text'])))
                        raise ValueError(f"material mismatch at ticket {q['id']}, offset {i}, grouped {grouped}, "
                                         f"Python and Rust codepoints {list(map(ord,text[i:i+8]))} vs "
                                         f"{list(map(ord,result['text'][i:i+8]))}")
                    if result['request_sha']!=sha256(wire).hexdigest():
                        raise ValueError(f"serialized request mismatch at ticket {q['id']}")
                    count+=1
            native.stdin.close()
            if native.wait()!=0:
                raise RuntimeError("native harness exited with error")
        finally:
            if native.poll() is None:
                native.kill()
    print(f'round {round_id}: {len(payloads)} real tickets; {count} complete material and request-body matches',flush=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('exe',type=Path);p.add_argument('--db',required=True,type=Path)
    p.add_argument('--limit',type=int,default=0)
    args=p.parse_args()
    with TemporaryDirectory() as name,patch.object(socket.socket,'connect',side_effect=RuntimeError('offline replay')):
        home=Path(name);copy_database(args.db,home/'autopilot.db')
        app=PipelineMixin();app.store=Store(home/'autopilot.db');app.settings=config.load(home)
        try:
            rows=app.store.all("SELECT * FROM questions WHERE status<>'SKIPPED' ORDER BY id DESC")
            if args.limit:rows=rows[:args.limit]
            payloads=[app.question_payload(row) for row in reversed(rows)]
            for n in range(3):compare(args.exe,payloads,config.bundle_dir(),n+1)
        finally:app.store.db.close()

if __name__=='__main__':
    main()
