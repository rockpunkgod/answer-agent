"""Exercise the cross-page choice binding on the stored OCR of adjacent real photos."""
import collections,json,sqlite3,subprocess,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import printed_choices as original

def main():
    exe,home=sys.argv[1:3]
    db=sqlite3.connect((Path(home)/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)
    groups=collections.defaultdict(list)
    for q,mid,text in db.execute("select m.question_id,m.id,m.text from messages m join questions q on q.id=m.question_id "
            "where m.kind='image' and q.status!='SKIPPED' order by m.question_id,m.id"):
        groups[q].append(dict(question_id=q,image_number=len(groups[q])+1,text=text or ""))
    db.close()
    cases=[];expected=[];accepted=[]
    for q,photos in groups.items():
        for a,b in zip(photos,photos[1:]):
            p,f=a["text"],b["text"]
            cat=dict(image_catalog=photos); task=dict(type="七选五",images=[a["image_number"]])
            choices=original.split_gap_options(p,f)
            bound=original.bind_gap_options(cat,task)
            cases.append(dict(p=p,q=f,catalog=cat,task=task));expected.append([choices,bound])
            if choices:accepted.append((q,a["image_number"],b["image_number"]))
    run=subprocess.run([exe],input=json.dumps(cases,ensure_ascii=False).encode(),capture_output=True,check=True)
    actual=json.loads(run.stdout)
    assert actual==expected
    assert (217,3,4) in accepted
    print(json.dumps(dict(adjacent_pairs=len(cases),accepted=accepted,identical=len(expected))))
if __name__=="__main__":main()
