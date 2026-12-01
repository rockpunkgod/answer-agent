"""Check work order 295 against its seven original pages and the student's twelve requested numbers."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "rust/research")]
from record_contract import copy_database
from helpdesk.autopilot import brain, config
from helpdesk.autopilot.pipeline import PipelineMixin
from helpdesk.autopilot.store import Store
from verify_writing_followup import ask

ORIGINAL = [
    ("阅读理解", "21", [4662]),
    ("阅读理解", "28,31", [4663, 4664]),
    ("阅读理解", "33,34,35", [4665, 4666]),
    ("完形填空", "42,44,49,53,54,55", [4667, 4668]),
]
OPTIONS_33 = ["melted much faster", "proved much more radioactive",
              "flowed more slowly", "possessed a greater thickness"]


def compare(settings, row, question, argv):
    by_number = {page["image_number"]: page["id"] for page in question["image_catalog"]}
    stored = json.loads(row["plan"])
    context = json.loads(row["context_plan"])

    def signature(plan):
        return [(t["type"], t["targets"], [by_number[i] for i in t["images"]]) for t in plan["tasks"]]

    for run in range(1, 4):
        teacher = brain.DeepSeek(settings)
        checked_teacher = brain.DeepSeek(settings)
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf8") as native:
            grade = ask(native, dict(id=295, source_grade=True))["grading"]
            page = next(p for p in grade["images"] if p["message_id"] == 4668)
            grammar = next(r for m in page["materials"] if m["type"] == "语法填空"
                           for r in m["items"] if str(r["number"]) == "56")
            assert not grammar["correction"] and grammar["mark"] == "看不清"
            assert any(n["number"] == "53" and "duty" in n["text"] for n in page["page_questions"])
            for inputs in (stored[:-1], stored):
                response = json.dumps(dict(needs_answer=True, type=row["kind"], targets=row["targets"],
                                           reason=row["reason"], context_missing=False, tasks=inputs,
                                           scope=context["scope"], source_question_ids=context["source_question_ids"],
                                           coverage=context.get("coverage", [])), ensure_ascii=False)
                calls = []

                def recorded(model, messages, **opts):
                    calls.append([deepcopy(messages), opts["timeout"], opts.get("purpose")])
                    return response

                teacher._chat = lambda *args, **kwargs: response
                old = teacher.classify(question)
                checked_teacher._chat = recorded
                checked_teacher.classify(dict(question, grading=grade))
                new = ask(native, dict(id=295, responses=[response] * 2))
                assert calls == new["calls"], "classifier input changed"
                assert signature(old) == ORIGINAL + [("语法填空", "56", [4668])]
                assert signature(new["plan"]) == ORIGINAL
            for index, task in enumerate(new["plan"]["tasks"], 1):
                messages = ask(native, dict(id=295, task=task, index=index, total=4))["messages"]
                current = messages[-1]["content"]
                if index == 3:
                    words = "".join(re.findall("[a-z0-9]", current.lower()))
                    assert all(option.replace(" ", "") in words for option in OPTIONS_33)
                    assert "去哪找" in current
                if index == 4:
                    assert all(n in task["focus"] for n in ("42", "53", "54", "55"))
                    assert "第53题：duty不生硬吗？" in current
            native.stdin.close()
        assert native.returncode == 0
        print(f"round {run}: 7 originals, 12 named questions, 4 tasks, confirmed cross-page options; paid calls 0",
              flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("handoff", "home", "internal"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()

    def offline(name, params):
        if name == "socket.connect":
            raise RuntimeError("offline business replay")

    sys.addaudithook(offline)
    with TemporaryDirectory() as directory:
        home = Path(directory)
        (home / "writing-followup-shadow").touch()
        copy_database(args.home / "autopilot.db", home / "autopilot.db")
        shutil.copyfile(args.home / "config.json", home / "config.json")
        app = PipelineMixin()
        app.settings = config.load(home)
        app.store = Store(home / "autopilot.db")
        with closing(app.store.db), patch.object(config.Settings, "thumbs_dir", property(lambda _: args.home / "thumbs")):
            row = app.store.one("SELECT * FROM questions WHERE id=295")
            question = app.question_payload(row)
            originals = [p for p in question["parts"] if p["kind"] == "image"]
            assert [p["id"] for p in originals] == list(range(4662, 4669))
            assert all(Path(p["image_path"]).is_file() for p in originals)
            runtime = next((args.internal / "onnxruntime").rglob("onnxruntime.dll"))
            models = next((args.internal / "rapidocr").rglob("PP-OCRv6_rec_small.onnx")).parent
            compare(app.settings, row, question, [args.handoff, home, args.home / "thumbs",
                                                  config.bundle_dir(), runtime, models])


if __name__ == "__main__":
    main()
