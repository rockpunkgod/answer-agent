"""Cross-check the Rust example with a frozen copy of natural billing receipts.

Usage: python rust/tests/verify_usage.py PATH_TO_EXAMPLE SOURCE_DATA_DIRECTORY
Only aggregated counts and comparisons leave this process on stdout.
"""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import json
import shutil
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import brain, usage
from helpdesk.autopilot.writing_units import image_part
from PIL import Image


def fingerprints(source, receipts):
    prompt = brain.CLASSIFY_PROMPT.format(types='\n'.join(f'   - {k}：{v}' for k, v in brain.TYPE_HINTS.items()))
    system = {"role": "system", "content": prompt}
    original = json.loads(json.dumps(usage._prompt_blocks([system])[0]))
    seen = sum(r.get("purpose") == "classify" and (r.get("prompt_blocks") or [None])[0] == original
               for r in receipts)
    assert seen, "current system block was not found among real receipts"
    batches = [[system]]
    db = sqlite3.connect((source / "autopilot.db").as_uri() + "?mode=ro", uri=True)
    with db:
        photos = db.execute("SELECT m.question_id,m.image_path,m.text FROM messages m "
                            "JOIN questions q ON q.id=m.question_id WHERE m.kind='image' "
                            "AND q.status!='SKIPPED' AND m.image_path IS NOT NULL ORDER BY m.id DESC")
        qids = set()
        for qid, path, text in photos:
            if qid in qids or not text or not Path(path).is_file():
                continue
            with Image.open(path) as image:
                photo = image_part(image, 1024)
            batches.append([system, {"role": "user", "content": [{"type":"text","text":text}, photo]}])
            qids.add(qid)
            if len(qids) == 3:
                break
    db.close()
    assert qids
    return batches, seen, sorted(qids)


def call_from(row, at):
    usage_fields = {"prompt_tokens": row.get("prompt", 0), "prompt_cache_hit_tokens": row.get("hit", 0),
                    "prompt_cache_miss_tokens": row.get("miss", 0), "completion_tokens": row.get("output", 0),
                    "completion_tokens_details": {"reasoning_tokens": row.get("reasoning", 0)}}
    return {**{k: row.get(k) for k in ("question_id", "provider", "model", "purpose")},
            "at": at, "response": {"usage":usage_fields}}


def check(executable, source, clock, hours, prompts, calls):
    settings = SimpleNamespace(data_dir=source)
    since = clock - hours * 3600
    real_localtime = time.localtime
    def fixed_localtime(t=None):
        return real_localtime(clock if t is None else t)
    with patch("time.time", return_value=clock), patch("time.localtime", fixed_localtime):
        rows = usage.lines(settings, since)
        summary = usage.summary(settings, hours)
    expected = dict(read=rows, summary=summary, fingerprints=json.loads(json.dumps([usage._prompt_blocks(p) for p in prompts])), labels=[
        usage.describe(summary, "deepseek", only={"classify", "batch_plan_review"}),
        usage.describe(summary, "deepseek", besides={"classify", "batch_plan_review"}),
        usage.describe(summary, "u2", label="调用"), usage.describe(summary, "youdao", label="去手写")])
    with TemporaryDirectory() as folder:
        isolated = SimpleNamespace(data_dir=Path(folder))
        for c in calls:
            with patch("time.time", return_value=c["at"]), usage.question(c["question_id"]):
                if c["provider"] == "deepseek":
                    usage.deepseek(isolated, c["model"] or "", c["response"], c["purpose"], c.get("messages"))
                else:
                    usage.record(isolated, c["provider"], c["purpose"], c["model"] or "")
        expected["files"] = sorted(p.name for p in Path(folder).iterdir())
        with patch("time.localtime", fixed_localtime):
            expected["written"] = usage.lines(isolated, since)
    inputs = dict(source=str(source), clock=clock, hours=hours, prompts=prompts, calls=calls)
    output = subprocess.run([executable], input=json.dumps(inputs, ensure_ascii=False).encode("utf8"),
                            capture_output=True, check=True)
    result = json.loads(output.stdout)
    for key in expected:
        assert result[key] == expected[key], "Python/Rust mismatch in " + key
    return expected


def main():
    executable, source = sys.argv[1], Path(sys.argv[2]).resolve()
    with TemporaryDirectory() as directory:
        snapshot = Path(directory)
        for file in source.glob("usage-????-??.jsonl"):
            shutil.copyfile(file, snapshot / file.name)
        receipts = [json.loads(line) for file in sorted(snapshot.glob("usage-*.jsonl"))
                    for line in file.read_text("utf8").splitlines() if line.endswith("}")]
        prompts, confirmed, qids = fingerprints(source, receipts)
        clock = max(r["at"] for r in receipts)
        calls = [call_from(r, r["at"]) for r in receipts]
        for ix, c in enumerate(calls):
            if c["purpose"] in ("answer", "classify") and ix % 13 == 0:
                c["messages"] = prompts[ix % len(prompts)]
        hours = (clock - min(r["at"] for r in receipts) + 1) / 3600
        entire = check(executable, snapshot, clock, hours, prompts, calls)
        day = check(executable, snapshot, clock, 24, [], [])
        next_month = (datetime.fromtimestamp(clock).replace(day=1) + timedelta(days=33)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        before = next(c for c in reversed(calls) if c["provider"] == "deepseek")
        rollover = [dict(before, at=next_month - 0.25), dict(before, at=next_month)]
        boundary = check(executable, snapshot, next_month + 1, 48, [], rollover)
        print(json.dumps(dict(real_rows=len(entire["read"]), day_rows=len(day["read"]),
                              writes=len(entire["written"]), system_receipts_matched=confirmed,
                              fingerprint_ticket_ids=qids, boundary_files=boundary["files"],
                              day_labels=day["labels"]), ensure_ascii=False))


if __name__ == "__main__":
    main()
