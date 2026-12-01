"""Compare native checks against frozen incoming photos and generated answer receipts, entirely offline."""
import argparse
from pathlib import Path
import json
import os
import shutil
import subprocess
from tempfile import TemporaryDirectory

from compare_question_review import scenarios
from record_contract import copy_database, digest
from helpdesk.autopilot import gap_review, align, blank_evidence, checked_papers, cloze_reference, grading, search, segments, semantic_review, store
from helpdesk.autopilot.common import question_numbers
from helpdesk.autopilot.pipeline import PipelineMixin


def cases(db, paper, only):
    data = []
    for src in scenarios(db):
        if src['setup'] or (only and src['id'] not in only):
            continue
        row = db.one('SELECT context_plan,search_result FROM questions WHERE id=?', (src['id'],))
        result = json.loads(row['search_result'] or '{}') or {}
        q = dict(src['payload'], context_plan=json.loads(row['context_plan'] or '{}') or {}, search_result=result)
        # Only retain evidence which can be read from the original receipt. Volatile
        # enrich() dictionaries and external calls are deliberately not reconstructed.
        for index, task in enumerate(src['tasks']):
            numbers = set(map(str, question_numbers(task.get('targets') or '')))
            if not numbers:
                numbers.update(str(n) for n in search.summary_answers(src['summary'] or '', grammar=task.get('type')=='语法填空'))
            data.append(dict(id=src['id'], index=index, q=q, t=task, numbers=sorted(numbers), body=src['answer'] or '',
                             summary=src['summary'] or '', paper=paper and bool(numbers)))
    return data


def reference(c):
    q,t,n,body,summary=c['q'],c['t'],set(c['numbers']),c['body'],c['summary']
    photos=[p for p in q['image_catalog'] if p['image_number'] in (t.get('images') or [])]
    pages=segments.task_pages(q,t)
    original=checked_papers.reviewed_ink_notes(
        photos,t.get('type',''),question_numbers((t.get('targets') or '').split('（')[0].split('(')[0]),
        whole_material=checked_papers.whole_material_name(t),grading=q.get('grading'),search=q.get('search_result'))
    r=dict(options=PipelineMixin._option_issues(q,t,summary,body),pages=pages,rows=segments.printed_rows(pages),missing=segments.missing_targets(t.get('targets') or '',summary),
           summary=search.summary_answers(summary,grammar=t.get('type')=='语法填空'),grade=grading.task_grading(q,t),
           corrections=PipelineMixin._corrections(q,t),reviewed=PipelineMixin._corrections(q,t,verified_only=True),
           keys=cloze_reference.reference_keys(q,t),cloze_notes=cloze_reference.verified_cloze_notes(q,t),ink=original,
           events=checked_papers.reading_events(q,t),repair=checked_papers.repair_printed_draft(q,t,body,summary),
           grammar=blank_evidence.grammar_blank_evidence(q['image_catalog'],q.get('cleaned_images'),t.get('images'),n,t.get('material') or ''),
           answers=PipelineMixin._task_keys(q,t),note=PipelineMixin._key_note(q,t,summary) or '',
           scope=checked_papers.checked_print_rows(photos,t.get('type',''),n))
    if t['type']=='语法填空':
        r['grammar_review']=[blank_evidence.numbered_explanations(body),blank_evidence.grammar_quote_conflicts(body,r['grammar']),blank_evidence.grammar_answer_conflicts(body,summary,r['grammar'])]
    r['followup']=segments.followup_summary(q,t,body,summary)
    if t['type']=='七选五':
        exam=dict(t)
        items,facts=gap_review.prepare(q,exam,n)
        r['gap']=[items,facts,gap_review.conflicts(body,summary,items,facts)]
    if c['paper']:
        r['paper']=semantic_review.material_items(q,t,n)
        r['proof']=semantic_review.source_text(r['paper'])
    images={p['image_number']:p for p in photos}
    r['align']=[align.align(cand,images[rec['image']].get('text') or '') for rec in q['search_result'].get('images') or []
                if rec['image'] in images for cand in search.candidates_for(rec,t)]
    return json.loads(json.dumps(r,ensure_ascii=False))


def main():
    p=argparse.ArgumentParser()
    p.add_argument('native',type=Path)
    p.add_argument('--history-db',required=True,type=Path)
    p.add_argument('--rounds',type=int,default=3)
    p.add_argument('--only',default='',help='comma separated ticket ids')
    p.add_argument('--paper',action='store_true',help='also recover localized original-photo text on both sides')
    p.add_argument('--private-output',type=Path,help='keep detailed comparisons locally outside the repository')
    a=p.parse_args(); only={int(n) for n in a.only.split(',') if n}
    with TemporaryDirectory() as d:
        root=Path(d); (root/'answer-evidence-replay-only').touch()
        copy_database(a.history_db,root/'history.db')
        db=store.Store(root/'history.db')
        try:
            inputs=cases(db,a.paper,only)
        finally:
            db.db.close()
        if not inputs: raise SystemExit('no matching real tasks')
        (root/'input.json').write_text(json.dumps(inputs,ensure_ascii=False),encoding='utf-8')
        # Physical lookup uses a real thumbnail, copied into the private home. Original photos are read-only.
        thumb_dir=a.history_db.parent/'thumbs'; (root/'thumbs').mkdir()
        for case in inputs:
            for photo in case['q']['image_catalog']:
                if not photo.get('image_path') and isinstance(photo['id'],int):
                    thumb=thumb_dir/f"{photo['id']}.png"
                    if thumb.is_file() and not (root/'thumbs'/thumb.name).exists():shutil.copyfile(thumb, root/'thumbs'/thumb.name)
        os.environ['ANSWER_AUTOPILOT_HOME']=str(root)
        expected=[reference(c) for c in inputs]
        if a.private_output:
            a.private_output.mkdir(parents=True,exist_ok=True)
            for name,value in [('input',inputs),('expected',expected)]:
                (a.private_output/(name+'.json')).write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
        for round in range(a.rounds):
            subprocess.run([a.native.resolve(),root],check=True)
            actual=json.loads((root/'output.json').read_text(encoding='utf-8'))
            if len(actual)!=len(inputs):raise AssertionError('native row count')
            diffs=[(c['id'],c['index'],k) for c,r,e in zip(inputs,actual,expected) for k in e if e[k]!=r.get(k)]
            if diffs:
                if a.private_output:(a.private_output/'actual.json').write_text(json.dumps(actual,ensure_ascii=False),encoding='utf-8')
                from collections import Counter
                raise AssertionError((dict(Counter(i[2] for i in diffs)),diffs[:24]))
        print(json.dumps(dict(rounds=a.rounds,questions=len({c['id'] for c in inputs}),tasks=len(inputs),
                              originals=len({photo['id'] for c in inputs for photo in c['q']['image_catalog']}),
                              alignments=sum(len(r['align']) for r in expected),material_rows=sum(len(r.get('paper') or {}) for r in expected),
                              digest=digest(expected)),ensure_ascii=False))
if __name__=='__main__': main()

