"""Compare title, layout and composer on archived, previously group-verified whole-window frames."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from PIL import Image
from helpdesk.autopilot import vision
from helpdesk.autopilot.reader import ReaderMixin


def main(args):
    # The QA scope module contains the watcher's configured six-group list.
    sys.path.insert(0,str(args.frames.parent))
    from scope import GROUPS
    reader=ReaderMixin();reader.settings=SimpleNamespace(groups=GROUPS)
    divergences=Counter();states=Counter();groups=set();expected_frames=0
    references=[];files=[]
    with tempfile.TemporaryDirectory(prefix="rust-controls-") as temp,subprocess.Popen(
        [args.executable],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8") as proc:
        path=Path(temp)/"pixels.bgrx"
        for png in sorted(args.frames.glob("*.png")):
            with Image.open(png) as im:
                image=im.convert("RGB")
            path.write_bytes(image.tobytes("raw","BGRX"))
            layout=vision.detect_layout(image)
            x,y,r,b=layout.header;box=(x,y,x+int((r-x)*0.8),b)
            raw=vision._frame_ocr(image,box)
            rows=[[list(map(int,bounds)),str(text),float(score)] for bounds,text,score in raw]
            title=vision.read_title(image,layout); matches=[reader.title_matches(title,name) for name in GROUPS]
            state=vision.inspect_composer(image,layout)
            reference=dict(chat=layout.chat,header=layout.header,composer=layout.composer,sidebar=layout.sidebar,
                background=layout.background,box=box,title=title,matches=matches,editor=vision.editor_point(layout),
                button=[state.send,state.enabled,state.blank])
            references.append(json.loads(json.dumps(reference)));files.append(str(png))
            fields=dict(path=str(path),size=image.size,client=image.size,layout=True,groups=GROUPS,ocr=rows)
            proc.stdin.write(json.dumps(fields,ensure_ascii=False)+"\n");proc.stdin.flush()
            observed=json.loads(proc.stdout.readline())
            for key,value in reference.items():
                if observed.get(key)!=json.loads(json.dumps(value)):divergences[key]+=1
            groups.update(i for i,yes in enumerate(matches) if yes)
            states["active" if state.enabled else "blank" if state.blank else "unknown"]+=1
            expected_frames+=1
        proc.stdin.close()
        if proc.wait():raise RuntimeError("native controls failed")
    native_ocr=Counter()
    if args.native:
        payload=dict(files=files,groups=GROUPS,runtime=str(args.runtime),models=str(args.models))
        out=subprocess.run([args.native],input=json.dumps(payload,ensure_ascii=False),capture_output=True,text=True,encoding="utf-8",check=True)
        actual=json.loads(out.stdout)
        if len(actual)!=len(references):raise RuntimeError("missing full frame")
        for observed,expected in zip(actual,references):
            for key in expected:
                if observed.get(key)!=expected[key]:native_ocr[key]+=1
    print(json.dumps(dict(verified_full_frames=expected_frames,groups_seen=len(groups),composer_states=states,differences=divergences,
                          end_to_end_ocr_differences=native_ocr if args.native else None)))
    return int(not expected_frames or bool(divergences) or bool(native_ocr))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("executable",type=Path);p.add_argument("frames",type=Path)
    p.add_argument("--native",type=Path);p.add_argument("--runtime",type=Path);p.add_argument("--models",type=Path)
    raise SystemExit(main(p.parse_args()))
