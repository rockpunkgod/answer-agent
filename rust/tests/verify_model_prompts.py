"""Byte-for-byte model prompt and planning order comparisons without model traffic."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
sys.path.insert(0,str(ROOT/'rust/research'))
from record_contract import copy_database
from helpdesk.autopilot import brain, config
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store

def digest(s):return sha256(s.encode('utf-8')).hexdigest()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('exe',type=Path);p.add_argument('--db',required=True,type=Path)
    args=p.parse_args()
    opts=config.load()
    with TemporaryDirectory() as name, patch.object(socket.socket,'connect',side_effect=RuntimeError('offline replay')):
        home=Path(name)
        copy_database(args.db,home/'autopilot.db')
        app=PipelineMixin()
        app.store=Store(home/'autopilot.db')
        app.settings=config.load(home)
        try:
            ids=[r['id'] for r in app.store.all("SELECT id FROM questions WHERE status<>'SKIPPED' ORDER BY id DESC LIMIT 35")]
            payloads=[app.question_payload(app.store.one("SELECT * FROM questions WHERE id=?",(q,))) for q in reversed(ids)]
            source_tickets=set()
            for round_no in range(3):
                cmds=[];expected=[]
                ds=brain.DeepSeek(opts)
                cmds.append({'mode':'classify'})
                expected.append(digest(brain.CLASSIFY_PROMPT.format(types='\n'.join(f'   - {k}：{v}' for k,v in brain.TYPE_HINTS.items()))))
                current_spec=opts.answer_spec
                for spec in ('',current_spec,'{skills} 自定义 {spec}'):
                    ds.settings.answer_spec=spec
                    for kind in [*brain.TYPES,*brain.ALIASES,'旧题型']:
                        cmds.append({'mode':'answer','kind':kind,'spec':spec})
                        expected.append(digest(ds._answer_system(kind)))
                ds.settings.answer_spec=current_spec
                def order(question,batches):
                    actual=ds._order_planning_batches(question,batches)
                    cmds.append({'mode':'order','id':question['id'],'student':question['student'],'batches':batches})
                    expected.append([digest(text) for text in actual])
                    source_tickets.add(question['id'])
                    return actual
                for question in payloads:
                    brain.DeepSeek.material(question,order_batches=order)
                    brain.DeepSeek.material(question,order_batches=order)
                proc=subprocess.run([args.exe,opts.skill_root,config.bundle_dir()],input=''.join(
                    json.dumps(c,ensure_ascii=False)+'\n' for c in cmds),capture_output=True,encoding='utf8',check=True)
                observed=[json.loads(line) for line in proc.stdout.splitlines()]
                if observed!=expected:
                    bad=[(i,c['mode'],c.get('id'),c.get('kind')) for i,c in enumerate(cmds)
                         if i>=len(observed) or expected[i]!=observed[i]]
                    raise AssertionError(f'Model material differs: {bad[:12]}')
                print(f'round {round_no+1}: {dict(Counter(c["mode"] for c in cmds))}, '
                      f'{len(source_tickets)} tickets with planning batches; all hashes match',flush=True)
        finally:
            app.store.db.close()

if __name__=='__main__':
    main()
