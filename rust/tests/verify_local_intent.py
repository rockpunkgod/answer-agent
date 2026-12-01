"""Verify real ticket inputs at the Ollama boundary and reuse the same observations in each port."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "rust/research")]
from record_contract import copy_database
from helpdesk.autopilot import config, local_intent
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store


class Captured(Exception):
    pass


def evidence(db, settings):
    app = PipelineMixin()
    app.settings = settings
    app.store = Store(db)
    try:
        for row in app.store.all("SELECT * FROM questions WHERE status!='SKIPPED' ORDER BY id"):
            q = app.question_payload(row)
            saved = json.loads(row.get("intent_result") or "{}") or {}
            yield q, saved
    finally:
        app.store.db.close()


def run(exe, payloads, settings, fresh, rounds):
    observations = {}
    original = local_intent.api
    observed = 0
    for round_id in range(1, rounds + 1):
        counts = dict(tickets=len(payloads), comparisons=0, prepared=0, reused=0, shared_local_responses=0)
        with subprocess.Popen([exe], encoding="utf-8", stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=1) as native:
            def exchange(v):
                native.stdin.write(json.dumps(v, ensure_ascii=False) + "\n")
                native.stdin.flush()
                return json.loads(native.stdout.readline())
            for q, stored in payloads:
                for action, saved in [("read", stored.get("reading") or {}), ("classify", stored)]:
                    for use_previous in (False, True):
                        previous = saved if use_previous else {}
                        calls, responses = [], []
                        def receive(cfg, path, body, timeout=None):
                            nonlocal observed
                            assert path == "/api/chat"
                            calls.append(body)
                            key = json.dumps(body, ensure_ascii=False)
                            if key not in observations and q["id"] in fresh:
                                observations[key] = original(cfg, path, body, timeout)
                                observed += 1
                            if key not in observations:
                                raise Captured()
                            responses.append(observations[key])
                            return responses[-1]
                        try:
                            with patch.object(local_intent, "api", receive):
                                if action == "read":
                                    value = local_intent.read_request(q, settings, previous)
                                else:
                                    value = local_intent.classify(q, settings, previous)
                            expected = {"calls": calls, "value": value}
                        except Captured:
                            expected = {"calls": calls, "error": "request captured"}
                        except ValueError as error:
                            expected = {"calls": calls, "error": str(error)}
                        actual = exchange(dict(action=action, q=q, model=settings.local_model, responses=responses,
                                               previous=previous, pending=[]))
                        if actual != expected:
                            differing = [k for k in set(actual) | set(expected) if actual.get(k) != expected.get(k)]
                            raise ValueError(f"ticket {q['id']} {action} previous={use_previous}, different fields {differing}")
                        counts["comparisons"] += 1
                        counts["prepared"] += len(calls)
                        counts["shared_local_responses"] += len(responses)
                        counts["reused"] += bool((actual.get("value") or {}).get("reused"))
                result = exchange(dict(action="correction", q=q, model=settings.local_model))
                assert result["value"] == local_intent.corrected_choice_plan(q), q["id"]
            native.stdin.close()
            assert native.wait() == 0
        print(f"round {round_id}: {counts}", flush=True)
    print(f"Additional local Ollama calls {observed}, additional hosted calls 0", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--local-orders", type=int, nargs="*", default=[])
    parser.add_argument("--only", type=int, nargs="*")
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    with TemporaryDirectory() as folder:
        db = Path(folder) / "autopilot.db"
        copy_database(args.db, db)
        settings = config.load(args.db.parent)
        orders = [(q, saved) for q, saved in evidence(db, settings) if not args.only or q["id"] in args.only]
        run(args.exe, orders, settings, set(args.local_orders), args.rounds)
