"""Compare real frozen answers, paper assignments and transactional makeup/disclosure on private copies."""
import argparse
from contextlib import nullcontext
from pathlib import Path
import json
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from record_contract import copy_database, digest
from helpdesk.autopilot import cloze_reference, photo_makeup, photo_requests, segments, store
from helpdesk.autopilot.common import settled_numbers

def scenarios(c):
    queries=[]
    for row in c.all("SELECT id,answer,summary,context_plan,plan,grading,intent_result,answer_messages FROM questions ORDER BY id"):
        i=row["id"]; ctx=json.loads(row["context_plan"] or "{}") or {}
        ps=c.all("SELECT id,group_name,kind,text,role,quote,question_id,image_path FROM messages WHERE question_id=? ORDER BY id",(i,))
        ids=ctx.get("catalog_ids") or []
        images=[]
        for n,mid in enumerate(ids,1):
            image=c.one("SELECT id,kind,text,question_id,image_path FROM messages WHERE id=?",(mid,))
            if image:images.append(dict(image,image_number=n))
        history=c.all("SELECT id FROM questions WHERE group_name=(SELECT group_name FROM questions WHERE id=?) AND student=(SELECT student FROM questions WHERE id=?) AND id<? ORDER BY id",(i,i,i))
        payload=dict(id=i,parts=ps,image_catalog=images,history=history[-2:])
        if row['grading']:payload["grading"]=json.loads(row['grading'])
        if row['intent_result']:payload['reading']=(json.loads(row['intent_result']) or {}).get('reading')
        task=json.loads(row['plan'] or '[]') or []
        text=' '.join((p['text'] or '') for p in ps if p['kind']=='text' and p['role']=='student')
        case=dict(id=i,payload=payload,tasks=task,answer=row["answer"],summary=row["summary"],setup=[],skip=sorted(settled_numbers(text)))
        queries.append(case)
        if c.get(f'photo_makeup_for:{i}'):
            # Unwind the actual supplement and subsequent replies in this private
            # transaction to replay the state immediately before it was scheduled.
            cutoff=c.get(f'photo_makeup_for:{i}')
            queries.append(dict(case,setup=[
                dict(sql="DELETE FROM kv WHERE key=?",values=[f'photo_makeup_for:{i}']),
                dict(sql="UPDATE questions SET status='READY' WHERE id>=? AND group_name=(SELECT group_name FROM questions WHERE id=?) AND student=(SELECT student FROM questions WHERE id=?)",values=[cutoff,i,i])]))
        frozen=json.loads(row["answer_messages"] or "[]") or []
        for t in task:
            if cloze_reference.reference_page(payload,t) is None or not frozen:continue
            # A frozen paper may already include the attribution. Restore only the
            # receipt state/attribution, retaining the actual archived explanation.
            clause='你这张卷子第46空旁的红笔标的是 A（response），完整同文资料给的是 D（communication）。'
            old=[p.replace(clause,'') for p in frozen]
            upd,note=cloze_reference.source_disclosure_parts(payload,t,old)
            if not note:continue
            idx=next(k for k,(a,b) in enumerate(zip(old,upd)) if a!=b)
            for sent,receipt,limit in ((0,False,1500),(0,False,50),(idx+1,False,1500),(0,True,1500)):
                setup=[dict(sql="UPDATE questions SET status='SENDING',answer=?,answer_messages=?,sent_segments=? WHERE id=?",values=[(row["answer"] or "").replace(clause,''),json.dumps(old,ensure_ascii=False),sent,i])]
                if receipt:setup.append(dict(sql="INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)",values=[f"delivery_pending:{i}",'{"phase":"prepared"}']))
                queries.append(dict(case,setup=setup,max=limit))
            break
    return queries

def reference(c,case):
    i,q,t=case["id"],case["payload"],case["tasks"]
    missing=[];bound=photo_requests.bind_photo_requests(q,t,missing=missing)
    notes=[segments.check_summary(case["answer"] or "",case["summary"] or "",writing=b) for b in (False,True)]
    named=photo_requests.named_only_numbers(q);skip=set(case['skip'])
    planning=dict(named=sorted(named),followup=photo_requests.followup_batch(q),method=[photo_requests.unpictured_method_question(q,task) for task in t],
                  numbered=photo_requests.numbered_photo_tasks(q,t,skip),restrict=photo_requests.restrict_named_tasks(t,named),
                  respect=photo_requests.respect_numbered_questions(q,t),marked=photo_requests.bind_marked_tasks(q,t,skip),
                  whole=photo_requests.bind_marked_tasks(q,t,skip,whole_batch=i),printed=[photo_requests._printed(p) for p in q['image_catalog']])
    planning=json.loads(json.dumps(planning,ensure_ascii=False))
    c.db.execute("SAVEPOINT review_case")
    try:
        for op in case["setup"]:c.run(op["sql"],op["values"])
        last=c.one("SELECT COALESCE(MAX(id),0) AS n FROM events")['n']
        with patch.object(c,'tx',lambda:nullcontext(c.db)):
            n=photo_makeup.queue_missing_photos(c,i)
            disclosure=photo_makeup.disclose_pending_reference(c,i,case.get("max",1500))
        new=c.one("SELECT kind,targets,reason,plan,context_plan,ack_state,context_searched FROM questions WHERE id=?",(n,))
        answer=c.one("SELECT answer,answer_messages FROM questions WHERE id=?",(i,))
        events=c.all("SELECT level,text,question_id FROM events WHERE id>? ORDER BY id",(last,))
        return dict(notes=notes,bound=bound,missing=missing,supplement=n,new=new,disclose=disclosure,answer=answer,events=events,planning=planning)
    finally:
        c.db.execute("ROLLBACK TO review_case");c.db.execute("RELEASE review_case")

def main():
    p=argparse.ArgumentParser();p.add_argument('exe',type=Path);p.add_argument('--history-db',type=Path,required=True);p.add_argument('--rounds',type=int,default=3);a=p.parse_args()
    with TemporaryDirectory() as temp:
        h=Path(temp);(h/"review-shadow-only").touch();copy_database(a.history_db,h/"autopilot.db");c=store.Store(h/"autopilot.db")
        try:
            cases=scenarios(c);expected=[reference(c,case) for case in cases]
        finally:c.db.close()
        (h/"in.json").write_text(json.dumps(cases,ensure_ascii=False),encoding="utf-8")
        for n in range(a.rounds):
            subprocess.run([a.exe,h],check=True)
            got=json.loads((h/"out.json").read_bytes())
            diff=[(case["id"],key) for case,rs,py in zip(cases,got,expected,strict=True) for key in py if rs.get(key)!=py[key]]
            if diff:
                fields=[(case['id'],k) for case,rs,py in zip(cases,got,expected) for k in py['planning'] if rs.get('planning',{}).get(k)!=py['planning'][k]]
                raise AssertionError((len(diff),diff[:60],fields[:60]))
        from collections import Counter
        print(json.dumps(dict(rounds=a.rounds,through=max(c['id'] for c in cases),scenarios=len(cases),frozen_answers=sum(bool(c['answer']) for c in cases),notes=len(cases)*2,plans=sum(len(c['tasks']) for c in cases),bound_changes=sum(r['bound']!=c['tasks'] for c,r in zip(cases,expected)),missing=sum(len(r['missing']) for r in expected),supplements=sum(bool(r['supplement']) for r in expected),disclosure=Counter(r['disclose']['result'] for r in expected),digest=digest(expected))))
if __name__=='__main__':main()

