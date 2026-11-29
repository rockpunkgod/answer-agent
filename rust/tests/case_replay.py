"""Verify cursor archives and retention against Python in two disposable roots."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import cursor
from helpdesk.autopilot.store import Store

def main(a):
    counts=Counter();diff=Counter()
    with tempfile.TemporaryDirectory(prefix="cursor-archive-replay-") as t,subprocess.Popen([a.exe],stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding="utf-8") as proc:
        py,rs=Path(t)/"py",Path(t)/"rust"
        for d in (py,rs):d.mkdir();(d/"test-owned").touch()
        def call(action,**args):
            proc.stdin.write(json.dumps(dict(action=action,directory=str(rs),**args),ensure_ascii=False)+"\n");proc.stdin.flush()
            return json.loads(proc.stdout.readline())
        def check(k,a,b):
            counts[k]+=1
            if a!=b:diff[k]+=1
        cases=sorted(a.data.glob("cursor-cases*/*/case.json"))
        written=0
        for path in cases:
            scene=json.loads(path.read_bytes());frames=sorted((path.parent/"frames").glob("*.png"))[:2]
            if not frames:continue
            detail={k:scene[k] for k in ("view","pages","tail","saved","state","ledger","decision","note") if k in scene}
            with closing(cursor.CaseRecorder(py)) as recorder:
                reference=recorder.record(scene["group"],scene["kind"],frames=[p.read_bytes() for p in frames]+[None],**detail)
            result=call("write",group=scene["group"],kind=scene["kind"],detail=detail,frames=[str(f) for f in frames]+[None])
            expected=json.loads((reference/"case.json").read_bytes());actual=json.loads((Path(result)/"case.json").read_bytes())
            expected.pop("at");actual.pop("at");check("manifest",expected,actual)
            for f in (reference/"frames").glob("*.png"):
                check("frame_bytes",hashlib.sha256(f.read_bytes()).digest(),hashlib.sha256((Path(result)/"frames"/f.name).read_bytes()).digest())
            written+=1
            if written==12:break
        for d in (py,rs):
            root=d/"cursor-cases"
            (root/"foreign.txt").write_bytes(b"foreign")
            fake=root/"20260101-010101-000000-group-unknown"
            fake.mkdir();(fake/"frames").mkdir();(fake/"case.json").write_text("{}",encoding="utf8")
        with closing(cursor.CaseRecorder(py,keep_days=0)) as recorder:
            check("prune",recorder.prune(reserve=0),call("prune",days=0))
        def preserved(directory):
            return sorted(str(p.relative_to(directory/"cursor-cases")) for p in (directory/"cursor-cases").rglob("*"))
        check("preserved_paths",preserved(py),preserved(rs))
        with closing(cursor.CaseRecorder(py,keep_days=0)) as recorder:
            check("budget",recorder.prune(reserve=recorder.MAX_BYTES),call("prune",days=0,reserve=recorder.MAX_BYTES))
        store=Store(py/"test.sqlite3")
        try:
            for stamp in (10000.,10001.,10002.,10003.,13600.,13600.,13601.,17200.):
                with patch.object(cursor.time,"time",return_value=stamp):
                    check("claim",cursor.CaseRecorder.claim_shadow_report(store,"测试"),call("claim",group="测试",now=stamp))
        finally:store.db.close()
        proc.stdin.close()
        if proc.wait():raise RuntimeError("归档对照未退出")
    print(json.dumps(dict(counts=counts,differences=diff)))
    return bool(diff) or not written
if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("exe",type=Path);p.add_argument("data",type=Path)
    raise SystemExit(main(p.parse_args()))

