"""Differential replay on local copies of the SQLite ledger and genuine archived cursor cases."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from helpdesk.autopilot import cursor, vision
from helpdesk.autopilot.delivery import DeliveryMixin
from helpdesk.autopilot.store import Store, event_timestamp
from helpdesk.autopilot.segments import answer_messages
from tests.test_cursor_receipt import CAPTURED, ReceiptCursorTests


class Replay:
    def __init__(self, program):
        self.program = program
        self.counts = Counter()
        self.errors = []
        self.error_count = Counter()

    def check(self, op, identity, wanted, **fields):
        self.program.stdin.write(json.dumps(dict(op=op, **fields), ensure_ascii=False) + "\n")
        self.program.stdin.flush()
        actual = json.loads(self.program.stdout.readline())
        self.counts[op] += 1
        if actual != json.loads(json.dumps(wanted)):
            self.error_count[op] += 1
            if len(self.errors) < 15:
                self.errors.append((op, identity))
        return actual


def scenes(data, replay):
    paths = sorted(data.glob("cursor-cases*/*/case.json"))
    for idx, path in enumerate(paths):
        case = json.loads(path.read_text(encoding="utf-8"))
        trace = case.get("decision") or {}
        now = trace.get("observed_at") or case["at"]
        state = (cursor.CursorState.from_dict(case["state"]) if case.get("state") else
                 cursor.CursorState.from_legacy(case.get("saved"), case.get("tail")))
        view = [cursor.Observation(**v) for v in case.get("view") or []]
        ledger = case.get("ledger") or []
        if case.get("state"):
            replay.check("state",idx,state.to_dict(),state=case["state"])
        legacy=cursor.CursorState.from_legacy(case.get("saved"),case.get("tail"))
        replay.check("legacy",idx,legacy.to_dict(),saved=case.get("saved"),tail=case.get("tail"))
        messages=[SimpleNamespace(**dict(v.to_dict(),box=[0,v.y,0,v.y])) for v in view]
        captured=cursor.CursorState.captured(messages,now,ledger)
        replay.check("captured",idx,captured.to_dict(),view=[vars(m) for m in messages],now=now,ledger=ledger)
        ack = trace.get("ack_text") or "收到"
        bottom = trace.get("bottom") or {}
        hours = trace.get("stale_hours", 3)
        before = [v.to_dict() for v in view]
        cursor.annotate_clocks(view, now)
        replay.check("clocks", idx, [v.to_dict() for v in view], view=before, now=now)
        rs = cursor.Locator(ack).locate(view, state, ledger, bottom_confirmed=bottom.get("confirmed", True),
                now=datetime.fromisoformat(now), stale_hours=hours)
        replay.check("locate", idx, rs.to_dict(), view=[v.to_dict() for v in view], state=state.to_dict(),
                     ledger=ledger, bottom=bottom.get("confirmed", True), now=now, hours=hours, ack=ack)
        for pos, obs in enumerate(view):
            replay.check("keys", (idx, pos), [vision.text_key(obs.text), vision.norm_name(obs.text), cursor.plain(obs.text)], a=obs.text)
            if obs.side=="center":
                dt = cursor.clock_time(obs.text, now)
                replay.check("clock", (idx,pos), dt.isoformat() if dt else None, a=obs.text, b=now)
            if pos and (pos<3 or pos%20==0):
                other = view[pos-1]
                pair(replay, (idx,pos), obs, other)
    # Archived #168 corrected-ACK scene, along with its known counterexamples.
    for change in ({}, {"minute":"19:07"},{"question":""},{"question":"老师，这里的时态应该怎么判断？"},{"recipient":"小片白云"}):
        tail, messages = ReceiptCursorTests().scene(**change)
        state = cursor.CursorState.from_legacy({}, tail)
        view = cursor.observations_from_messages(messages,CAPTURED)
        result = cursor.Locator().locate(view,state,now=datetime.fromisoformat(CAPTURED))
        replay.check("locate", "168", result.to_dict(), view=[o.to_dict() for o in view],
                     state=state.to_dict(),ledger=[],bottom=True,now=CAPTURED,hours=3,ack="收到")
    return len(paths)


def pair(replay, label, first, second):
    a, b = first.text, second.text
    entry = {"kind":"answer","text":b}
    wanted = [vision.similar(a,b),vision.shared_run(a,b),vision.hamming(a,b),DeliveryMixin._covered(a,b),
              cursor.covers(a,b),cursor.quote_variant(a,b),cursor.same(first,second),DeliveryMixin._receipt_match(first,b),
              cursor.ledger_covers(first,entry)]
    replay.check("pair",label,wanted,a=a,b=b,first=first.to_dict(),second=second.to_dict(),entry=entry)


def ledger_checks(dbpath, replay):
    store=Store(dbpath)
    ledger = cursor.SendLedger(store)
    try:
        rows = store.all("SELECT id,group_name,sent_segments,answer_messages,answer FROM questions WHERE id IN (51,56,142,168) ORDER BY id")
        historical = {}
        for row in rows:
            group = row["group_name"]
            ident = row["id"]
            source = ledger.answers_before(group, "2099-01-01T00:00:00+09:00",question_ids=[ident])
            historical[ident] = dict(archived=len(source),draft_segments=row["sent_segments"])
            for ids,cut,through in [([ident],"2099-01-01T00:00:00+09:00",None),([],"9999999999",None),(None,"broken",ident),
                                    ([ident],9999999999,None),([ident],0,None),([ident],False,None),
                                    ([ident],source[0]["at"] if source else "0",ident)]:
                results = ledger.answers_before(group,cut,question_ids=ids,through_question=through)
                replay.check("answers",ident,results,group=group,until=cut,ids=ids,through=through)
            if source:
                for entry in source:
                    o=cursor.Observation(side="right",kind="text",fingerprint=vision.text_key(entry["text"]),text=entry["text"])
                    shorter=cursor.Observation(side="right",kind="text",fingerprint=vision.text_key(entry["text"][1:]),text=entry["text"][1:])
                    pair(replay,ident,o,shorter)
            # Insert, duplicate, roll back, and restart using the same genuine outgoing text on each DB copy.
            parts = answer_messages(row,1500)
            for idx,body in enumerate(parts):
                stamp = datetime.fromisoformat("2026-11-29T22:00:00+09:00")
                fields=dict(group=group,text=body,index=idx,question_id=ident,kind="answer",at=stamp.isoformat())
                for rollback in (True, False, False) if idx in (0,len(parts)-1) else (False,):
                    try:
                        with patch("helpdesk.autopilot.cursor.datetime") as now,store.tx():
                            now.now.return_value=stamp
                            receipt=ledger.append(group,body,index=idx,question_id=ident)
                            if rollback:
                                raise InterruptedError
                    except InterruptedError:
                        pass
                    replay.check("append",ident,receipt,rollback=rollback,**fields)
                if idx==0:
                    replay.check("reopen",ident,None)
                    store.db.close(); store=Store(dbpath);ledger=cursor.SendLedger(store)
            for n in [0,1,60,300,-3]:
                replay.check("recent",ident,ledger.recent(group,n),group=group,n=n)
            replay.check("answers",ident,ledger.answers_before(group, "9999999999",question_ids=[ident]),
                         group=group,until="9999999999",ids=[ident],through=None)
        return historical
    finally:
        store.db.close()


def main(args):
    with tempfile.TemporaryDirectory(prefix="rust-cursor-replay-") as temp:
        native_db,python_db = (Path(temp)/name for name in ["native.db","python.db"])
        with closing(sqlite3.connect((args.data/"autopilot.db").resolve().as_uri()+"?mode=ro",uri=True)) as source:
            with closing(sqlite3.connect(native_db)) as cloned: source.backup(cloned)
        shutil.copyfile(native_db,python_db)
        with subprocess.Popen([args.executable,native_db],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8") as p:
            replay=Replay(p)
            try:
                for value in (None,False,True,0,1701234567,1701234567.25,"1701234567"," 123.5 ","NaN","Infinity","bad",
                              "2026-11-29","2026-11-29T21:00","2026-11-29 21:00:01","2026-11-29T21:00:01+09:00",
                              "2026-11-29T21:00:01Z","2026-11-29T21:00:01.123456789+01:30"):
                    replay.check("timestamp",type(value).__name__,event_timestamp(value),value=value)
                scene_count=scenes(args.data,replay)
                historical=ledger_checks(python_db,replay)
            finally:
                p.stdin.close()
            if p.wait(): raise RuntimeError("native cursor adapter failed")
        print(json.dumps({"scenes":scene_count,"orders":historical,"checks":replay.counts,
                          "diff":replay.error_count,"examples":replay.errors},ensure_ascii=False))
        return int(bool(replay.errors))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable",type=Path)
    parser.add_argument("data",type=Path)
    raise SystemExit(main(parser.parse_args()))
