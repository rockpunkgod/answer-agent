"""Compare U2 pass inputs on photographed corrections before the transport."""
import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import bottom_ink, desk_ink, grading, reading_ink

def digest(data):
    return hashlib.sha256(data.encode() if isinstance(data,str) else data).hexdigest()

def collect(path):
    image=grading._upright(path)
    mask,colour,_=grading._detect_mark_ink(image)
    mask,desk=desk_ink.recover(image,mask,colour)
    boxes=grading.red_marks(mask)
    frame=reading_ink.framed_rows(image,mask,colour,boxes)
    bottom=bottom_ink.find(image,mask,colour)
    if bottom and not frame:boxes.extend(bottom['boxes'])
    student,red=grading.separate(image,mask)
    context=reading_ink.printed_mark_context(image,boxes)
    labelled=grading._labelled(red,boxes)
    halves=[digest(s) for s in grading._halves(student)]
    markings=[digest(s) for s in grading._halves(labelled if boxes else image)]
    calls=[]
    def capture(prompt,url):
        calls.append((digest(prompt),digest(url)))
        return '{}'
    grading._read_marks(image, boxes, capture, colour, stem_context=context, separated=red)
    singles=[]
    for x,y,r,b in boxes:
        area=(max(0,x-260),max(0,y-70),min(image.width,r+160),min(image.height,b+70))
        hand=student.crop(area)
        ImageDraw.Draw(hand).rectangle((x-area[0]-4,y-area[1]-4,r-area[0]+4,b-area[1]+4),outline=(0,70,220),width=3)
        singles.append(digest(grading._url(hand,2.0)))
    return [list(map(list,boxes)), {str(k):v for k,v in context.items()}, digest(labelled.tobytes()), halves, markings, sorted(calls), singles]

def main():
    exe,home,internal=map(Path,sys.argv[1:4])
    with sqlite3.connect((home/'autopilot.db').resolve().as_uri()+'?mode=ro',uri=True) as db:
        rows=db.execute("select question_id,image_path from messages where kind='image' and question_id in (115,116,202,209,210,230,281) and image_path is not null order by id").fetchall()
    jobs=[];expected=[];ids=[]
    for q,path in rows:
        if Path(path).is_file():jobs.append(path);expected.append(collect(path));ids.append(q)
    data=dict(paths=jobs,runtime=str(next((internal/'onnxruntime').rglob('onnxruntime.dll'))),
              models=str(next((internal/'rapidocr').rglob('PP-OCRv6_rec_small.onnx')).parent))
    child=subprocess.run([exe],input=json.dumps(data).encode(),capture_output=True,check=True)
    result=[]
    for boxes,context,labelled,halves,marks,singles in json.loads(child.stdout):
        result.append([boxes,context,labelled,halves,marks,sorted(tuple(s[:2]) for s in singles),[s[2] for s in singles]])
    diffs=[(ids[i],i,[n for n in range(7) if x[n]!=y[n]]) for i,(x,y) in enumerate(zip(result,expected,strict=True)) if x!=y]
    print(json.dumps(dict(orders=sorted(set(ids)),pages=len(jobs),halves=4*len(jobs),marks=sum(len(v[0]) for v in expected),difference=diffs)),flush=True)
    assert jobs and not diffs

if __name__=='__main__':
    main()
