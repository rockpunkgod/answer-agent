"""Compare the Rust sender formatter with 4a2558d against already sent local orders."""
import argparse
import collections
import json
from pathlib import Path
import random
import sqlite3
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import segments as ref


def expected(item):
    text = item["text"]
    limit = item.get("limit", 1500)
    parts = ref.writing_blocks(text)
    try:
        frozen = ref.freeze_messages(parts, item.get("prefix", ""), limit)
    except ValueError as error:
        frozen = {"error": str(error)}
    try:
        saved = ref.answer_messages(item.get("row", {}), limit)
    except ValueError:
        saved = {"error": "json"}
    replacement = item.get("replacements")
    return {
        "split_summary": ref.split_summary(text),
        "split_unclear": ref.split_unclear(text),
        "unclear_request": ref.unclear_request(item.get("template", ""), item.get("unclear_parts", [])),
        "without_retake_requests": ref.without_retake_requests(text),
        "segments": ref.segments(text, limit),
        "writing_blocks": parts,
        "freeze_messages": frozen,
        "answer_messages": saved,
        "machine_sentences": ref.machine_sentences(text),
        "humanize": ref.humanize(text, replacement.get if replacement is not None else None),
    }


def edges():
    yield {
        "text": "  前段。\n【看不清】9，9；十一、12\n【看不清】9、٣、12\n后段。\n【汇总】9B",
        "template": "{空号}：{看不清处}。{blanks}",
        "unclear_parts": [
            ["卷一", ["10", "2", "2", "١٢", "3"],
             {"10": "末行", "2": "末行", "١٢": "末行", "3": "只有答题卡"}, "空"],
            ["卷一", ["3"], {"3": "只有答题卡"}, "空"],
        ],
    }
    yield {"text": "先找态度，麻烦把第31题再拍清楚，选项一起带上。请补拍。"
                   "这里不用再拍清楚。\n【范文开始】再拍一张。保留。\n【范文结束】结尾。"}
    yield {"text": "图片４的OCR里有 cat 和12。图片 5呢？程序识别不准！", "replacements": {
        "第４张图的OCR里有 cat 和12。": "第４张图有 cat 和12。",
        "程序识别不准！": "等一下。",
    }}
    yield {"text": "\x1c正文！）ABC🙂\n\n后段。？\n第９题选B，第１２题选C。\x1d", "limit": 3, "prefix": "＠林🙂 "}
    yield {"text": "好的。\n【范文开始】x\n\nY 【范文结束】\n后段", "limit": 1, "prefix": "🌟 "}
    yield {"text": "孤立【范文结束】孤立\n【范文开始】第一篇【范文开始】第二篇", "limit": 4}
    yield {"text": "按原题号汇总。最后汇总" + "答" * 401, "limit": 100}
    yield {"text": "首段\n第12题B apple，第15题A dog", "row": {"answer": "旧内容", "answer_messages": "{"}, "limit": 0}
    yield {"text": "原稿。\n【汇总】前\n【汇总】后", "limit": -1}
    rng = random.Random(91714)
    markers = ["📝", "一个字", "】", "！", "”", "?", "！）", "\x1d", "A ", "D，", "。", "\n",
               "【范文开始】", "【范文结束】", "【看不清】12，12\n", "图片2", "【汇总】",
               "你能重拍吗？", "【看不清】\n", "按题号汇总", "OCR", "我能接着讲，", "识别结果"]
    for _ in range(180):
        yield {"text": "".join(rng.choices(markers, k=rng.randint(0, 40))),
               "limit": rng.randint(1, 35), "prefix": "同学，"}


def history(connection):
    query = ("SELECT id, answer, answer_messages, summary FROM questions "
             "WHERE status='SENT' AND length(answer)>0 ORDER BY id")
    for ident, answer, frozen, summary in connection.execute(query):
        row = {"answer": answer, "answer_messages": frozen}
        yield "answer", ident, {"text": answer, "row": row}
        if summary:
            yield "with_summary", ident, {"text": answer + "\n【汇总】" + summary, "row": row}
        if frozen:
            chunks = json.loads(frozen)
            for ordinal, chunk in enumerate(chunks):
                yield "frozen_message", (ident, ordinal), {"text": chunk, "limit": 87}
    # Read recorded confirmed versions separately. Edited answers can differ from this journal.
    receipts = collections.OrderedDict()
    for group, value in connection.execute(
        "SELECT key, value FROM kv WHERE key LIKE 'send_ledger:%' OR key LIKE 'sent_answer_receipts:%'"
    ):
        for entry in json.loads(value):
            if entry.get("kind") == "answer" and entry.get("text"):
                key = (group.split(":")[1], entry.get("id"), entry.get("question_id"))
                receipts[key] = (entry["question_id"], entry["text"])
    for number, text in receipts.values():
        yield "confirmed_receipt", number, {"text": text}


def run(executable, database):
    counts = collections.Counter()
    differences = collections.Counter()
    samples = []
    orders = []
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as connection:
        connection.execute("BEGIN")
        with subprocess.Popen([executable], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, encoding="utf-8") as native:
            def check(kind, label, item):
                counts[kind] += 1
                if kind == "answer":
                    orders.append(label)
                native.stdin.write(json.dumps(item, ensure_ascii=False) + "\n")
                native.stdin.flush()
                result = json.loads(native.stdout.readline())
                reference = json.loads(json.dumps(expected(item), ensure_ascii=False))
                for name in reference:
                    if result[name] != reference[name]:
                        differences[name] += 1
                        if len(samples) < 30:
                            samples.append((kind, label, name))
            for number, edge in enumerate(edges()):
                check("edge", number, edge)
            for kind, ident, item in history(connection):
                check(kind, ident, item)
            native.stdin.close()
            if native.wait():
                raise RuntimeError("native formatter exited with an error")
    print(json.dumps({"counts": counts, "orders": [min(orders), max(orders)] if orders else [],
                      "differences": differences, "first_differences": samples}, ensure_ascii=False))
    return int(bool(differences))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    raise SystemExit(run(args.executable, args.database))
