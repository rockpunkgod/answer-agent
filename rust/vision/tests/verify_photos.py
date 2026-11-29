"""Compare native decoding and unmodified photo selection against real intake images."""
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from helpdesk.autopilot import images


def main():
    executable, data, shadow = sys.argv[1:4]
    captures = Path(shadow)/"shadow-originals"
    rows = [json.loads(line) for line in (captures/"receipts.jsonl").read_text("utf8").splitlines()]
    with TemporaryDirectory() as directory:
        today = datetime.now()
        stamp = int(today.timestamp())
        cache = Path(directory)/"account"/"Cache"/"Image"/today.strftime("%Y-%m")
        cache.mkdir(parents=True)
        paths, thumbs, qids = [], [], []
        for _, qid, msg, cached, saved in rows:
            original, thumb = Path(saved), Path(data)/"thumbs"/f"{msg}.png"
            if not original.is_file() or not thumb.is_file():
                continue
            target = cache/Path(cached).name
            if target.exists() and target.read_bytes() != original.read_bytes():
                raise RuntimeError("different originals share a cache name")
            shutil.copyfile(original,target)
            paths.append(str(original)); thumbs.append(str(thumb)); qids.append(qid)
        assert len(set(qids)) >= 2
        files = list(dict.fromkeys(paths+thumbs))
        expected = []
        for name in files:
            im = images._load(name)
            fingerprints = [sha256(images._signature(im,size).tobytes()).hexdigest() for size in ((24,32),(80,80))]
            expected.append([list(im.size),sha256(im.tobytes()).hexdigest(),fingerprints])
        decisions = []
        with patch("time.time",return_value=stamp):
            for _ in range(3):
                matched = [images.find_original(images._load(p),directory,72) for p in thumbs]
                decisions.append([Path(p).name if p else None for p in matched])
        args = dict(files=files,thumbs=thumbs,stamp=stamp,cache=directory)
        result = json.loads(subprocess.run([executable],input=json.dumps(args).encode(),capture_output=True,check=True).stdout)
        pix = sum(a[:2]==b[:2] for a,b in zip(result["pixels"],expected))
        sig = sum(x==y for a,b in zip(result["pixels"],expected) for x,y in zip(a[2],b[2]))
        matched = sum(a==b for a,b in zip(result["decisions"],decisions))
        selected = sum(p is not None for p in decisions[0])
        print(json.dumps(dict(tickets=sorted(set(qids)),pairs=len(thumbs),files=len(files),exact_pixels=pix,
                              exact_signatures=sig,signature_count=2*len(files),matching_rounds=matched,
                              baseline_selected=selected),ensure_ascii=False))
        assert result["pixels"]==expected, "pixel or signature parity mismatch"
        assert result["decisions"]==decisions, "chosen source differs from 4a2558d"


if __name__=="__main__":
    main()
