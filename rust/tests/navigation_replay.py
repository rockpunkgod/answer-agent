"""Window navigation verified with real archived frames rendered in a private, offscreen HWND."""
import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
from PIL import Image
from window_replay import PrivateWindow
from helpdesk.autopilot import cursor, vision, wecom
from helpdesk.autopilot.reader import ReaderMixin

def main(a):
    sys.path.insert(0,str(a.frames.parent))
    from scope import GROUPS
    reader=ReaderMixin()
    reader.settings=SimpleNamespace(groups=GROUPS)
    diff=Counter();counts=Counter();first=None
    with subprocess.Popen([a.exe,a.runtime,a.models],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf-8") as child:
        def compare(req,reference,key):
            child.stdin.write(json.dumps(req,ensure_ascii=False)+"\n");child.stdin.flush()
            actual=json.loads(child.stdout.readline());expected=json.loads(json.dumps(reference,default=lambda v:v.item()))
            if expected!=actual:
                if isinstance(expected,dict):
                    for k,v in expected.items():
                        if actual.get(k)!=v:diff[key+"."+k]+=1
                else:diff[key]+=1
            counts[key]+=1
        for f in sorted(a.frames.glob("*.png")):
            im=Image.open(f).convert("RGB");layout=vision.detect_layout(im);frame=SimpleNamespace(image=im)
            choices=[reader._list_matches(frame,layout,g,unambiguous=u,full=t) for g in GROUPS for u,t in [(False,False),(True,False),(False,True)]]
            expected=dict(choices=choices,search=vision.search_box_point(im,layout),badges=vision.badge_counts(im,layout,GROUPS),empty=bool(vision.empty_chat(im)))
            compare(dict(file=str(f),groups=GROUPS),expected,"sidebar")
            if first is None:
                first=(im,layout,next(g for g in GROUPS if reader.title_matches(vision.read_title(im,layout),g)))
        if first is None:raise RuntimeError("没有完整截图")
        im,layout,g=first;signals={};messages=vision.parse_chat(im,layout,viewport_signals=signals)
        last=next((m for m in reversed(messages) if m.side!="center" and m.kind!="name"),None)
        gap=round((layout.composer[1]-last.box[3])/vision.layout_unit(layout)) if last else None
        with PrivateWindow(im) as window,patch.object(wecom,"find_main_window",side_effect=AssertionError("private window only")):
            compare(dict(private_handle=window.handle,name=g,groups=GROUPS),
                    dict(stable=True,confirmed=not signals["jump"] and gap is not None and 10<=gap<=60,gap=gap,jump=signals["jump"],rounds=1),"private_window")
            counts["wheel_messages"]=sum(m[0]==0x20a for m in window.messages)
            if not counts["wheel_messages"] or any(m[0] in (0x201,0x202,0x100,0x101,0x102) for m in window.messages):diff["private_window_events"]+=1
        for folder in a.cases:
            pairs=0
            for case in sorted(folder.glob("*/frames")):
                saved=sorted(case.glob("*.png"))
                for i in range(len(saved)):
                    if i==0 and len(saved)>1:continue
                    fa,fb=saved[max(0,i-1)],saved[i];one=Image.open(fa).convert("RGB");two=Image.open(fb).convert("RGB")
                    l1=SimpleNamespace(chat=(0,0,*one.size));l2=SimpleNamespace(chat=(0,0,*two.size))
                    move=cursor.content_shift(one,l1,two,l2)
                    compare(dict(file=str(fa),older=str(fb)),move,"shift")
                    counts["shift."+("unknown" if move is None else "past_page" if move<0 else "stationary" if move==0 else "overlap")]+=1
                    pairs+=1
                    if pairs>=a.pairs:break
                if pairs>=a.pairs:break
        child.stdin.close()
        if child.wait():raise RuntimeError("原生窗口验收未退出")
    print(json.dumps(dict(counts=counts,differences=diff)))
    return bool(diff)
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("exe","runtime","models","frames"):p.add_argument(k,type=Path)
    p.add_argument("--cases",nargs="*",type=Path,default=[]);p.add_argument("--pairs",type=int,default=50)
    raise SystemExit(main(p.parse_args()))

