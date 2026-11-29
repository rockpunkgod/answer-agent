"""Read frozen business screenshots, match originals, and stitch overlapping chat views."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from PIL import Image

def call(proc,request):
    proc.stdin.write(json.dumps(request,ensure_ascii=False)+"\n")
    proc.stdin.flush()
    response=proc.stdout.readline()
    if not response:raise RuntimeError("native reader closed its output")
    return json.loads(response)

def clean(row):
    return row["side"]=="left" and row["kind"]=="image" and not row.get("cut")

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for field in ("capture","reader","bundle","receipt","scratch"):parser.add_argument(field,type=Path)
    parser.add_argument("--scroll-path",nargs="+",type=int,help="Visually verified view indexes, top of conversation to bottom")
    a=parser.parse_args()
    order=json.loads(a.receipt.read_text("utf8"))
    expected={p["sha256"]:p["id"] for p in order["parts"] if p["kind"]=="image" and p.get("sha256")}
    lookup={hashlib.sha256(Path(p["path"]).read_bytes()).hexdigest():Path(p["path"]) for p in order["nearby_cache"] if Path(p["path"]).is_file()}
    assert expected.keys()<=lookup.keys(),"original cache window expired"
    args=dict(stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf8")
    root=a.scratch;root.mkdir(parents=True,exist_ok=True)
    ort=next((a.bundle/"onnxruntime").rglob("onnxruntime.dll"))
    models=next((a.bundle/"rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent
    with TemporaryDirectory(dir=root) as work:
        cache=Path(work)/"cache";month=order["at"][:7]
        for sha,source in lookup.items():
            target=cache/"test"/"Cache"/"Image"/month
            target.mkdir(parents=True,exist_ok=True)
            shutil.copy2(source,target/(sha+source.suffix))
        for index in range(3):
            with subprocess.Popen([a.capture,ort,models],**args) as cap,subprocess.Popen([a.reader],**args) as stitch:
                pages=[];ids={};counts=Counter()
                try:
                    for frame in order["frames"]:
                        with Image.open(frame) as im:
                            rgb=im.convert("RGB");patch=rgb.crop((14,0,rgb.width-14,rgb.height))
                            bg=Counter(patch.get_flattened_data() if hasattr(patch,"get_flattened_data") else patch.getdata()).most_common(1)[0][0]
                        page=call(cap,dict(file=frame,background=bg,cache_root=str(cache),recover_from=str(cache)))["messages"]
                        for row in page:
                            sha=row.get("original_sha256")
                            if clean(row) and sha in expected:
                                ids[row["fingerprint"]]=expected[sha];counts[sha]+=1
                        pages.append(page)
                    assert counts.keys()==expected.keys(),"missing photographed message"
                    # Observer images are taken while the duty reader scrolls upward from the latest view.
                    # Pick physically connected views by suffix/prefix overlap. Never sort by the expected ID.
                    merged=pages[0]
                    def keys(rows):return [(r["side"],r["kind"],r["fingerprint"]) for r in rows if not r.get("cut")]
                    movement=pages[1:]
                    if a.scroll_path:
                        # An observer can miss the middle of a scroll. Its frames do not carry wheel direction.
                        # Use the same older/newer inputs the duty reader obtains from its scroll command.
                        merged=pages[a.scroll_path[0]]
                        for j in a.scroll_path[1:]:
                            merged=call(stitch,dict(op="join",older=merged,newer=pages[j]))[0]
                        movement=[]
                    for page in movement:
                        old,new=keys(page),keys(merged)
                        def overlap(first,second):
                            return max((n for n in range(1,min(len(first),len(second))+1) if first[-n:]==second[:n]),default=0)
                        up=overlap(old,new);down=overlap(new,old)
                        if up and up>=down:
                            merged=call(stitch,dict(op="join",older=page,newer=merged))[0]
                        elif down:
                            merged=call(stitch,dict(op="join",older=merged,newer=page))[0]
                    seq=list(dict.fromkeys(ids[m["fingerprint"]] for m in merged if clean(m) and m["fingerprint"] in ids))
                    print(json.dumps({"ticket":order["id"],"round":index+1,"frame_count":len(pages),"raw_matches":sum(counts.values()),"merged_ids":seq}),flush=True)
                    if seq!=list(expected.values()):raise AssertionError("merged order differs from received messages")
                finally:
                    cap.stdin.close();stitch.stdin.close()
if __name__=="__main__":main()
