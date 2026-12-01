"""Differential on real chat PNGs. Emits only aggregate counts. Uses local OCR, without a window or model API."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import vision, images, config

def digest(image):
    return hashlib.sha256(image.tobytes()).hexdigest()

def record(m):
    extra=dict(m.extra)
    if 'previous_observations' in extra:
        extra['previous_observations']=[record(old) for old in extra['previous_observations']]
    return dict(side=m.side,sender=m.sender,kind=m.kind,text=m.text,box=list(m.box),
                fingerprint=m.fingerprint,cut=m.cut,sender_cut=m.sender_cut,extra=extra)

def reference(file,whole,photo_enabled,previous,settings):
    image=Image.open(file).convert("RGB")
    layout=vision.detect_layout(image) if whole else SimpleNamespace(chat=(0,0,*image.size),background=vision._mode(np.asarray(image)[:,14:-14]))
    rows=vision._frame_ocr(image,layout.chat)
    req={"file":str(file),"previous":previous}
    if not whole:req["background"]=list(map(int,layout.background))
    names={};photos={};visited=[]
    read=vision.ocr
    def read_name(im,*args,**kwargs):
        result=read(im,*args,**kwargs);names[digest(im)]=result;return result
    def matches(im):
        key=digest(im);visited.append(key)
        if key not in photos:
            photos[key]=bool(images.matches_cached_photo(im,settings.wecom_cache_root,settings.image_lookback_hours))
        return photos[key]
    signals={}
    with patch.object(vision,"_frame_ocr",return_value=rows),patch.object(vision,"ocr",side_effect=read_name):
        messages=vision.parse_chat(image,layout,previous_cursor=previous,matches_photo=matches if photo_enabled else None,viewport_signals=signals)
        unread=vision.unread_above(image,layout)
    if photo_enabled:req["photos"]=photos
    expected=dict(messages=[dict(record(m),thumbnail=digest(m.thumb) if m.thumb is not None else None) for m in messages],
                  jump=signals["jump"],unread=unread,photos=sorted(visited))
    inputs=json.loads(json.dumps(dict(ocr_rows=rows,names=names),default=lambda v:v.item()))
    return req,inputs,expected

def main(a):
    files=[(p,True) for p in sorted(a.frames.glob("*.png"))]
    if a.list:
        listed=json.loads(a.list.read_bytes())
        files.extend((Path(p),False) for p in listed[:a.count] if Path(p).is_file())
    if not files:raise ValueError("没有截图")
    counts=Counter();divergence=Counter();fail=[];settings=config.load()
    with subprocess.Popen([a.exe,a.runtime,a.models],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding='utf-8') as child:
        for i,(file,whole) in enumerate(files):
            for previous in a.previous:
                req,ocr,expected=reference(file,whole,a.photos,previous,settings)
                kinds=Counter(m["kind"] for m in expected["messages"])
                counts.update(kinds);counts["cut"]+=sum(m["cut"] for m in expected["messages"])
                counts["quotes"]+=sum("quote" in m["extra"] for m in expected["messages"]);counts["frames"]+=1
                counts["photo_positive"]+=sum(req.get("photos",{}).values())
                for mode in (("raw","native") if a.both else ("native",)):
                    extra=ocr if mode=="raw" else (dict(cache_root=str(settings.wecom_cache_root),lookback=settings.image_lookback_hours) if a.photos else {})
                    child.stdin.write(json.dumps(dict(req,**extra),ensure_ascii=False)+"\n");child.stdin.flush()
                    result=json.loads(child.stdout.readline())
                    for k,v in expected.items():
                        if result[k]==v:continue
                        if k=="messages" and len(result[k])==len(v):
                            for m,n in zip(v,result[k]):
                                for field in m:
                                    if m[field]!=n[field]:divergence[(mode,field)]+=1
                        else:divergence[(mode,k)]+=1
                        fail.append((i,previous,mode,k))
        child.stdin.close()
        if child.wait():raise RuntimeError("解析器未正常退出")
    print(json.dumps(dict(counts=counts,differences={".".join(k):v for k,v in divergence.items()},frame_indices=fail[:30]),default=int,ensure_ascii=True))
    return bool(divergence)
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("exe","runtime","models","frames"):p.add_argument(k,type=Path)
    p.add_argument("--list",type=Path);p.add_argument("--count",type=int,default=12)
    p.add_argument("--both",action="store_true");p.add_argument("--photos",action="store_true")
    p.add_argument("--previous",nargs="+",type=int,default=[0])
    raise SystemExit(main(p.parse_args()))

