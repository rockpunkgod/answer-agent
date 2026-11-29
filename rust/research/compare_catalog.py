"""Compare native image numbering to live-order snapshots before OCR corrections."""
import argparse
from contextlib import closing
import copy
import inspect
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from helpdesk.autopilot import config
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store
from record_contract import copy_database


class Captured(Exception):
    pass


def capture(app, row):
    fn = PipelineMixin.question_payload
    lines, first = inspect.getsourcelines(fn)
    def line_of(needle):
        return next(i for i, line in enumerate(lines, first) if line.strip() == needle)
    begin, end = line_of('context = {}'), line_of('from .photo_fragments import restore_crops')
    result = {}
    def trace(frame, event, arg):
        if frame.f_code is not fn.__code__:
            return
        if event == 'line' and frame.f_lineno == begin:
            values = frame.f_locals
            result['request'] = {
                'row': {k:row[k] for k in ('id','group_name','student','created_at','context_plan')},
                'makeup':values['makeup'], 'pictures':copy.deepcopy(values['pictures']),
                'parts': copy.deepcopy(values['parts'])}
        elif event == 'line' and frame.f_lineno == end:
            result['expected'] = {k:frame.f_locals[k] for k in ('pictures','context')}
            raise Captured
        return trace
    prior = sys.gettrace()
    try:
        sys.settrace(trace)
        app.question_payload(row)
    except Captured:
        return result['request'], result['expected']
    finally:
        sys.settrace(prior)
    raise AssertionError('image catalog observation point missing')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('exe',type=Path)
    parser.add_argument('--db',type=Path,required=True)
    args=parser.parse_args()
    with TemporaryDirectory() as tmp:
        home=Path(tmp); db=home/'autopilot.db'
        copy_database(args.db,db)
        app=PipelineMixin()
        app.settings=config.load(home)
        app.store=Store(db)
        try:
            all_rows=app.store.all("SELECT * FROM questions WHERE status<>'SKIPPED' ORDER BY id")
            for n in range(3):
                cases=[capture(app,row) for row in all_rows]
                raw=''.join(json.dumps(request,ensure_ascii=False)+'\n' for request,_ in cases)
                p=subprocess.run([args.exe,db],input=raw,capture_output=True,encoding='utf-8',check=True)
                lines=p.stdout.split('\n')
                assert lines.pop()==''
                assert len(lines)==len(cases)
                bad=[]
                for row,line,(_,expected) in zip(all_rows,lines,cases):
                    if json.loads(line)!=expected:
                        bad.append(row['id'])
                if bad:
                    raise AssertionError(f'image catalog differences on tickets: {bad}')
                counts=[len(c['pictures']) for _,c in cases]
                saved=sum(bool(c['context'].get('catalog_ids')) for _,c in cases)
                print(f"round {n+1}: {len(cases)} tickets; {sum(counts)} photo references; "
                      f"{saved} saved plans; 0 differences",flush=True)
        finally:
            app.store.db.close()


if __name__=='__main__':
    main()
