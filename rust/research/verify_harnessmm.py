"""Compare the local intention callback on a frozen, read-only business snapshot. No hosted model calls."""
from argparse import ArgumentParser
from contextlib import closing
from copy import deepcopy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch


def module(name, path):
    spec = importlib.util.spec_from_file_location("helpdesk.autopilot." + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def private_snapshot(src_path, target):
    with closing(sqlite3.connect(src_path.as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(target)) as out:
            src.backup(out)


def digest(v):
    return hashlib.sha256(json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def classify_boundary(engine, q):
    class AtProvider(Exception):
        pass
    def capture(model, messages, **kwargs):
        raise AtProvider(digest([model, messages, kwargs]))
    engine._chat = capture
    try:
        return ("plan", digest(engine.classify(q)))
    except AtProvider as exc:
        return ("request", str(exc))


def main():
    p = ArgumentParser(description=__doc__)
    p.add_argument("--candidate", type=Path, required=True)
    p.add_argument("--reference", type=Path, required=True)
    p.add_argument("--native", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--orders", type=int, nargs="*", default=[])
    args = p.parse_args()
    sys.path.insert(0, str(args.candidate))
    from helpdesk.autopilot import brain, config, local_intent as trial, intake_reuse as reuse
    from helpdesk.autopilot.pipeline import PipelineMixin
    from helpdesk.autopilot.store import Store
    ref = module("baseline_intent", args.reference / "helpdesk/autopilot/local_intent.py")
    base_brain = module("baseline_brain", args.reference / "helpdesk/autopilot/brain.py")
    home = Path(os.environ["LOCALAPPDATA"]) / "AnswerAutopilot"
    settings = config.load(home)
    with TemporaryDirectory() as temp:
        db = Path(temp) / "autopilot.db"
        private_snapshot(home / db.name, db)
        app = PipelineMixin()
        app.store = Store(db)
        app.settings = settings
        try:
            rows = app.store.all("select * from questions where status!='SKIPPED' order by id")
            screening = []
            cases = []
            for row in rows:
                q = app.question_payload(row)
                saved = json.loads(row["intent_result"] or "{}") or {}
                state = reuse.photo_question_state(q)
                if state:
                    read = saved.get("reading") or {}
                    if read and not read.get("reused"):
                        assessed = {**q, "reading":read, "_fresh_photo_read":(state,digest(read))}
                        decision = reuse.new_photo_decision(assessed, settings.local_model, saved.get("input_sha256"))
                        if decision:
                            screening.append([q["id"], saved.get("category"), read["explain"]])
                if row["id"] in args.orders:
                    cases.append(q)
        finally:
            app.store.db.close()
    result = {"cohort": len(rows), "last": rows[-1]["id"], "retrospective_eligible": screening, "cases": []}
    print("frozen screening", result, flush=True)
    api = trial.api
    hosted = 0
    native = subprocess.Popen([args.native], encoding="utf-8", stdin=subprocess.PIPE,stdout=subprocess.PIPE,bufsize=1)
    try:
        for q in cases:
            for field in ("reading", "intent", "_fresh_photo_read"):
                q.pop(field,None)
            recorded = []
            def observe(cfg,path,body,timeout=None):
                if path != "/api/chat":
                    raise AssertionError("only the local reader may run")
                value = api(cfg,path,body,timeout)
                recorded.append((body,value))
                return value
            with patch.object(ref,"api",observe):
                reading = ref.read_request(q, settings)
                baseline = ref.classify(q,settings)
            qid = q["id"]
            rounds = []
            for i in range(3):
                run = deepcopy(q)
                captured = []
                def replay(cfg,path,body,timeout=None):
                    index = len(captured)
                    if index >= len(recorded) or body != recorded[index][0]:
                        raise AssertionError(f"unexpected model input for {qid} at {index}")
                    captured.append(body)
                    return deepcopy(recorded[index][1])
                with patch.object(trial,"api",replay):
                    read = reuse.read_for_intake(run,settings)
                    run["reading"] = read
                    target = trial.classify(run,settings)
                if read != reading or (target["category"],target["action"]) != (baseline["category"],baseline["action"]):
                    raise AssertionError(f"local action changed on {qid}")
                billed_input = {"q": q, "action":"ingest","model":settings.local_model,
                                "responses":[o for _,o in recorded], "pending":[]}
                native.stdin.write(json.dumps(billed_input,ensure_ascii=False)+"\n")
                native.stdin.flush()
                other = json.loads(native.stdout.readline())
                if other != dict(calls=captured,value=dict(reading=read,intent=target)):
                    raise AssertionError(f"Rust differs from candidate on {qid} round {i}: {list(other)}")
                without = base_brain.DeepSeek(settings)
                with_guard = brain.DeepSeek(settings)
                before = without.material(dict(q, reading=reading, intent=baseline),order_batches=without._order_planning_batches)
                after = with_guard.material(dict(q, reading=read, intent=target),order_batches=with_guard._order_planning_batches)
                if before != after:
                    raise AssertionError(f"paid model material changed on {qid}")
                old_boundary = classify_boundary(without, dict(q, reading=reading, intent=baseline))
                new_boundary = classify_boundary(with_guard, dict(q, reading=read, intent=target))
                if old_boundary != new_boundary:
                    raise AssertionError(f"classifier dispatch changed on {qid}")
                receipt = target.get("route_receipt")
                skipped = len(recorded)-len(captured)
                if bool(receipt)!=bool(skipped) or skipped not in (0,1):
                    raise AssertionError(f"omission/receipt mismatch at {qid}")
                if receipt:
                    assert receipt["question_id"]==qid and receipt["callback_input"]==baseline["input_sha256"]
                    last = recorded[-1][1]
                    tokens = int(last.get("prompt_eval_count") or 0) + int(last.get("eval_count") or 0)
                    # Replay the identical receipt against a missing original and against a changed reader result.
                    pics = [p for p in run["parts"] if p["kind"]=="image"]
                    changed = deepcopy(run)
                    next(p for p in changed["parts"] if p["id"]==pics[0]["id"])["image_path"]=str(Path(temp)/"absent")
                    assert reuse.new_photo_decision(changed,settings.local_model,baseline["input_sha256"]) is None
                    another = next((p for other in cases if other["id"]!=qid for p in other["parts"]
                                    if p.get("image_path") and Path(p["image_path"]).is_file()
                                    and p["image_path"]!=pics[0]["image_path"]),None)
                    if another:
                        next(p for p in changed["parts"] if p["id"]==pics[0]["id"])["image_path"]=another["image_path"]
                        assert reuse.new_photo_decision(changed,settings.local_model,baseline["input_sha256"]) is None
                    changed = deepcopy(run)
                    changed["reading"]["knows_result"] = not changed["reading"].get("knows_result")
                    assert reuse.new_photo_decision(changed,settings.local_model,baseline["input_sha256"]) is None
                else:
                    tokens=0
                counts = [int(v.get("prompt_eval_count") or 0)+int(v.get("eval_count") or 0) for _,v in recorded]
                rounds.append({"calls_old":len(recorded),"calls_new":len(captured),"local_tokens_omitted":tokens,
                               "local_tokens_old":sum(counts),"local_tokens_new":sum(counts[:len(captured)]),
                               "preclassify_boundary":old_boundary, "skip":(read or {}).get("skip",[]),
                               "category":target["category"],"scope":(read or {}).get("explain",[]),
                               "material_sha256":hashlib.sha256(before.encode()).hexdigest(),"receipt":receipt})
            assert rounds.count(rounds[0])==3
            result["cases"].append({"id":qid, **rounds[0], "rounds":3})
            args.output.write_text(json.dumps(result, ensure_ascii=False,indent=2),encoding="utf8")
            print("case", qid, "calls",rounds[0]["calls_old"],rounds[0]["calls_new"], "local tokens",rounds[0]["local_tokens_omitted"],flush=True)
    finally:
        native.stdin.close()
        native.wait()
    result["hosted_calls"]=hosted
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf8")


if __name__ == "__main__":
    main()
