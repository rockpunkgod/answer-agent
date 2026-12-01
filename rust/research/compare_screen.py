"""Read archived full WeCom captures from disk and compare the native diagnostic without opening a window."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
from record_contract import digest
from helpdesk.autopilot import layout_check, vision
from PIL import Image


def baseline(path,layout):
    with Image.open(path) as source:
        im=source.convert("RGB")
    sizes=[]
    for w in (320,720,1600):
        img=im if im.width<=w else im.resize((w,round(im.height*w/im.width)))
        data=BytesIO();img.save(data,"JPEG",quality=60,optimize=True)
        sizes.append({"Ok":sha256(data.getvalue()).hexdigest()})
    places=vision.detect_layout(im)
    chat={"ok":True,"title":vision.read_title(im,places),"size":list(im.size),
          "messages":[dict(side=m.side,kind=m.kind,sender=m.sender,text=m.text[:80]) for m in vision.parse_chat(im,places)[-8:]]}
    diag=layout_check.check_image(im) if layout else None
    return dict(jpeg=sizes,chat={"Ok":chat},layout={"Ok":diag} if layout else None)


def main():
    p=argparse.ArgumentParser()
    for key in ("exe","captures","runtime","models"):p.add_argument(key,type=Path)
    p.add_argument("--rounds",type=int,default=3);p.add_argument("--layouts",type=int,default=3)
    opts=p.parse_args();files=sorted(opts.captures.glob("*.png"));assert files
    selected={i*len(files)//opts.layouts for i in range(opts.layouts)}
    references=[baseline(path,i in selected) for i,path in enumerate(files)]
    mismatches={};rounds=[]
    for n in range(opts.rounds):
        with subprocess.Popen([str(opts.exe),str(opts.runtime),str(opts.models)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf-8") as child:
            outcomes=[]
            for i,(path,ref) in enumerate(zip(files,references)):
                child.stdin.write(json.dumps(dict(image=str(path),layout=i in selected),ensure_ascii=True)+"\n");child.stdin.flush()
                line=child.stdout.readline()
                if not line:raise RuntimeError(f"screen verifier stopped with exit code {child.wait()}, check the OpenCV and ONNX runtime DLL paths")
                reply=json.loads(line)
                for k in ("jpeg","chat","layout"):
                    if reply[k]==ref[k]:continue
                    affected=None
                    if k=="jpeg":affected=[j for j,(a,b) in enumerate(zip(ref[k],reply[k])) if a!=b]
                    if k=="chat" and "Ok" in reply[k]:affected=[a for a in ref[k]["Ok"] if ref[k]["Ok"][a]!=reply[k]["Ok"].get(a)]
                    if k=="layout" and "Ok" in reply[k]:
                        affected=[a for a in ref[k]["Ok"] if ref[k]["Ok"][a]!=reply[k]["Ok"].get(a)]
                        if "checks" in affected:affected+=[(j,a["ok"],b["ok"],a["detail"],b["detail"]) for j,(a,b) in enumerate(zip(ref[k]["Ok"]["checks"],reply[k]["Ok"]["checks"])) if a!=b]
                    mismatches[n,i,k]=affected
                outcomes.append(digest(reply))
            child.stdin.close();child.wait(timeout=30);assert child.returncode==0
            rounds.append(digest(outcomes))
    print(json.dumps({"frames":len(files),"layouts":len(selected),"rounds":len(rounds),"digest":rounds[0],"differences":len(mismatches),
                      "detail":[[list(k),v] for k,v in mismatches.items() if k[0]==0]},ensure_ascii=False))
    if mismatches or len(set(rounds))!=1:raise SystemExit(1)


if __name__=="__main__":main()
