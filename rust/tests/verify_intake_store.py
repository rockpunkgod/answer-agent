"""Replay natural student arrivals through the original and Rust ticket attachment transactions."""
import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import shutil, sqlite3, subprocess, sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'rust/research'))
from record_contract import copy_database
from helpdesk.autopilot.reader import ReaderMixin
from helpdesk.autopilot.store import Store

def signature(path):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory=sqlite3.Row
        values={}
        for table in ['groups','questions','messages','kv','events','sqlite_sequence']:
            rows=[dict(r) for r in db.execute(f'SELECT * FROM {table} ORDER BY rowid')]
            if table=='kv':
                for row in rows:
                    row['value']=json.loads(row['value'])
            values[table]=rows
        return values

def roundtrip(reference,exe,home,order,opts):
    with closing(sqlite3.connect(reference)) as db:
        db.row_factory=sqlite3.Row
        parts=[dict(row) for row in db.execute("SELECT * FROM messages WHERE question_id=? AND role='student' AND side='left' ORDER BY id",(order,))]
        assert parts,order
    ppaths=[home/f'{order}-{lane}.db' for lane in ('reference','rust')]
    # Clone the original database for each case, then reconstruct the boundary
    # just before this specific student's batch. All writes stay in the copies.
    copy_database(reference,ppaths[0])
    with closing(sqlite3.connect(ppaths[0])) as db:
        db.execute('DELETE FROM messages WHERE id>=?',(parts[0]['id'],))
        db.execute('DELETE FROM questions WHERE id>=?',(order,))
        db.execute('DELETE FROM kv WHERE key IN (?,?,?,?)',tuple(f'{k}:{order}' for k in ('review','interrupt','marks_confirmed','incomplete')))
        db.commit()
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    shutil.copyfile(ppaths[0],ppaths[1])
    app=ReaderMixin();app.store=Store(ppaths[0]);app.settings=SimpleNamespace(local_intent_enabled=opts)
    expected=[]
    try:
        for row in parts:
            now=datetime.fromisoformat(row['seen_at']).timestamp()
            row.update(now=now,local_intent=opts)
            with patch('time.time',return_value=now),patch('helpdesk.autopilot.reader.now_iso',return_value=row['seen_at']),patch('helpdesk.autopilot.store.now_iso',return_value=row['seen_at']):
                with app.store.tx() as db:
                    qid=app._attach(row['group_name'],row['sender'],row['kind'],row['text'] or '')
                    mid=db.execute('INSERT INTO messages(group_name,side,sender,kind,fingerprint,text,image_path,role,question_id,seen_at,quote) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (row['group_name'],row['side'],row['sender'],row['kind'],row['fingerprint'],row['text'] or '',row['image_path'],'student',qid,row['seen_at'],row['quote'])).lastrowid
                expected.append([qid,mid])
    finally:
        app.store.db.close()
    proc=subprocess.run([exe,ppaths[1]],input=''.join(json.dumps(p,ensure_ascii=False)+'\n' for p in parts),
                        capture_output=True,encoding='utf-8',check=True)
    assert [json.loads(x) for x in proc.stdout.splitlines()]==expected, (order,'ticket or message linkage differs')
    a,b=map(signature,ppaths)
    if a!=b:raise AssertionError((order,'different persisted tables',[k for k in a if a[k]!=b[k]]))
    return len(parts)

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('exe',type=Path);p.add_argument('--db',type=Path,required=True)
    args=p.parse_args(); orders=[262,264,269,276,277,278,279,280]
    with TemporaryDirectory() as base:
        snapshot=Path(base)/'snapshot.db';copy_database(args.db,snapshot)
        for n in range(3):
            with TemporaryDirectory() as folder:
                count=sum(roundtrip(snapshot,args.exe,Path(folder),order,True) for order in orders)
            print(f'round {n+1}: {len(orders)} real batches, {count} student messages, six database tables match',flush=True)

if __name__=='__main__':
    main()
