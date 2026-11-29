"""Blind intake replay on frozen real chat screenshots and the photo files present when they arrived."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import ExitStack

import numpy as np
from PIL import Image
from chat_replay import vision
from reader_replay import Compare, Store

def folded_order(args, frames, parsed, source, fps, root):
    """Start at the latest screen, then feed consecutive, physically overlapping scrolls into the real Rust reader."""
    with ExitStack() as stack:
        def open_child(exe, extra):
            child=stack.enter_context(subprocess.Popen([exe,*extra],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf-8"))
            stack.callback(child.stdin.close)
            return child
        nav=open_child(args.navigator,[args.bundle/"onnxruntime/capi/onnxruntime.dll",args.bundle/"rapidocr/models"])
        reader=Compare(open_child(args.reader,[]))
        def shift(a,b):
            nav.stdin.write(json.dumps(dict(file=a,older=b),ensure_ascii=False)+"\n")
            nav.stdin.flush()
            return json.loads(nav.stdout.readline())
        view=[]
        for i,(frame,messages) in enumerate(zip(frames,parsed)):
            if i and frame["file"].split("-")[-1]==frames[0]["file"].split("-")[-1]:break
            if i:
                offset=shift(frames[i-1]["file"],frame["file"])
                if offset is not None and offset<=0:break
            for j,m in enumerate(messages):
                if m.get("thumbnail"):
                    l,t,r,b=m["box"]
                    with Image.open(frame["file"]) as img:thumb=img.convert("RGB").crop((l,t,r+1,b+1))
                    assert hashlib.sha256(thumb.tobytes()).hexdigest()==m["thumbnail"]
                    f=root/f"{i}-{j}.png";thumb.save(f);m["thumb"]=str(f)
            complete=[m for m in messages if not m["cut"]]
            if not i:latest=complete
            else:view.append(dict(rows=complete,shift=offset))
        (root/"test-owned").touch()
        with closing(sqlite3.connect(args.database.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            group=db.execute("SELECT group_name FROM questions WHERE id=?",(source["id"],)).fetchone()[0]
        db=Store(root/"rust.db")
        db.run("INSERT OR IGNORE INTO groups(name,enabled) VALUES(?,1)",(group,))
        db.db.close()
        expected=sum(1 for p in source["parts"] if p["role"]=="student")
        got=reader.call("view",dir=str(root),settings=dict(read_cursor_mode="active"),group=group,view=latest,older=view,
                        saved={},at=source["at"],epoch=datetime.fromisoformat(source["at"]).timestamp(),expected=expected,
                        signature="frozen",bottom=True,previous=1,group_state=dict(initialized=0,error_count=0,last_error=None))
        return [fps[m["fingerprint"]] for m in got.get("rows",[]) if m["fingerprint"] in fps], [p["shift"] for p in view],got.get("error")


def run(args):
    source = json.loads(args.order.read_bytes())
    paths = [Path(f) for f in source["frames"]]
    ids = [p["id"] for p in source["parts"] if p["kind"] == "image"]
    expected = {p["id"]: p["sha256"] for p in source["parts"] if p["kind"] == "image"}
    with closing(sqlite3.connect(args.database.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        fps={db.execute("SELECT fingerprint FROM messages WHERE id=?",(i,)).fetchone()[0]:i for i in ids}
    assert len(fps)==len(ids) and paths and ids
    frames=[]
    for p in paths:
        with Image.open(p) as im:
            bg = vision._mode(np.asarray(im.convert("RGB"))[:,14:-14])
        frames.append(dict(file=str(p),background=list(map(int,bg))))
    rounds=[]
    with tempfile.TemporaryDirectory(prefix="answer-blind-cache-") as tmp:
        cache = Path(tmp)
        for item in source["nearby_cache"]:
            p=Path(item["path"])
            month=datetime.fromisoformat(item["at"]).strftime("%Y-%m")
            dest=cache/"snapshot"/"Cache"/"Image"/month
            dest.mkdir(parents=True,exist_ok=True)
            target=dest/p.name
            shutil.copy2(p,target)
            with target.open("rb") as stream:
                assert hashlib.file_digest(stream,"sha256").hexdigest()==item["sha256"]
        for _ in range(3):
            seen=[]
            occurrences=Counter()
            wrong=[]
            observations=[]
            decoded=[]
            with subprocess.Popen([args.exe,args.bundle/"onnxruntime/capi/onnxruntime.dll",args.bundle/"rapidocr/models"],
                                  stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8") as child:
                for index,frame in enumerate(frames):
                    child.stdin.write(json.dumps(dict(**frame,photos={},cache_root=str(cache),lookback=72,recover_from=str(cache)),ensure_ascii=False)+"\n")
                    child.stdin.flush()
                    messages=json.loads(child.stdout.readline())["messages"]
                    decoded.append(messages)
                    observations.append([(m["kind"],m["side"],m["fingerprint"]) for m in messages])
                    for m in messages:
                        if m["cut"] or m["kind"]!="image" or m["side"]!="left":continue
                        i = fps.get(m["fingerprint"])
                        if i is None:continue
                        hash_=m.get("original_sha256")
                        if args.matcher:
                            left,top,right,bottom=m["box"]
                            with Image.open(frame["file"]) as image:
                                crop=image.convert("RGB").crop((left,top,right+1,bottom+1))
                            assert hashlib.sha256(crop.tobytes()).hexdigest()==m["thumbnail"]
                            file=cache/"visible.png"
                            crop.save(file)
                            payload=dict(stamp=int(datetime.fromisoformat(source["at"]).timestamp()),cache=str(cache),thumbs=[str(file)],files=[])
                            result=subprocess.run([args.matcher],input=json.dumps(payload),capture_output=True,encoding="utf-8",check=True)
                            choice=json.loads(result.stdout)["decisions"][0][0]
                            if choice:
                                with next(cache.glob("*/Cache/Image/*/"+choice)).open("rb") as original:
                                    hash_=hashlib.file_digest(original,"sha256").hexdigest()
                        if hash_ != expected[i]:
                            wrong.append(dict(frame=index,id=i,detected=hash_))
                        occurrences[i]+=1
                        if i not in seen:seen.append(i)
                child.stdin.close()
                if child.wait():raise RuntimeError("截图回放失败")
            order,offsets,error=(seen,[],None)
            if args.reader and args.navigator:
                root=cache/f"reader-{len(rounds)}";root.mkdir()
                order,offsets,error=folded_order(args,frames,decoded,source,fps,root)
            rounds.append(dict(order=order,first_appearance=seen,older_offsets=offsets,reader_error=error,counts=dict(occurrences),wrong=wrong,frames=len(frames),
                               observation_sha256=hashlib.sha256(json.dumps(observations,sort_keys=True).encode()).hexdigest()))
    result=dict(ticket=source["id"],photos=expected,candidates=len(source["nearby_cache"]),rounds=rounds)
    print(json.dumps(result))
    return any(v["wrong"] or v["order"]!=ids or v!=rounds[0] for v in rounds)


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for k in ["exe","bundle","database","order"]:p.add_argument(k,type=Path)
    p.add_argument("--matcher",type=Path,help="Independently verify the retained RGB checksum and run the standalone Rust original matcher.")
    p.add_argument("--reader",type=Path)
    p.add_argument("--navigator",type=Path)
    raise SystemExit(run(p.parse_args()))

