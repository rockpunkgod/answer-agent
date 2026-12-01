"""Compare native and reference HTTP GETs on one snapshot of real work orders."""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import os
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlencode

from record_contract import config, copy_database, digest, service


@contextmanager
def reference(home):
    from helpdesk.autopilot import common, balance, store
    settings = config.load(home)
    # Use the actual supervisor object, without starting its thread.
    api = service.Api(settings, service.Supervisor(settings), [None])
    runtime = json.loads((home / "shadow-runtime.json").read_text(encoding="utf-8"))
    at = runtime["millis"] / 1000
    api.started_at = runtime["started_at"]
    api._health = lambda: runtime["health"]
    class SnapshotTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(at,tz)
    try:
        with ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(api)) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with patch("time.time",return_value=at), patch.object(service,"datetime",SnapshotTime), patch.object(common,"datetime",SnapshotTime), patch.object(balance,"datetime",SnapshotTime), patch.object(store,"datetime",SnapshotTime):
                    yield server.server_port
            finally:
                server.shutdown()
                worker.join()
    finally:
        api.store.db.close()


@contextmanager
def native(home, executable):
    with subprocess.Popen([str(executable), str(home)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          encoding="utf-8") as child:
        try:
            address = child.stdout.readline().strip()
            host, port = address.split(":")
            if host != "127.0.0.1" or int(port) == 8770:
                raise RuntimeError("expected an isolated local port")
            try:
                yield int(port), child.pid
            except Exception as exc:
                exc.add_note(f"Native HTTP process exit code {child.poll()}")
                raise
        finally:
            child.terminate()
            child.wait(timeout=10)


def get(port, target):
    with closing(HTTPConnection("127.0.0.1", port, timeout=15)) as client:
        client.request("GET", target)
        response = client.getresponse()
        raw = response.read()
        if len(raw) != int(response.getheader("Content-Length")):
            raise RuntimeError("incorrect Content-Length")
        headers = {key: response.getheader(key) for key in
                   ("Content-Type", "Cache-Control", "X-Frame-Options", "Cross-Origin-Resource-Policy")}
        payload = json.loads(raw) if headers["Content-Type"].startswith("application/json") else sha256(raw).hexdigest()
        return dict(status=response.status, headers=headers, payload=payload)


def difference(a, b, path="$"):
    if type(a) is not type(b):
        return path + " (type)"
    if isinstance(a, dict):
        if a.keys() != b.keys():
            return path + " (fields)"
        for name in a:
            if changed := difference(a[name], b[name], path + "." + name):
                return changed
    elif isinstance(a, list):
        if len(a) != len(b):
            return path + " (length)"
        for i, (left, right) in enumerate(zip(a, b)):
            if changed := difference(left, right, f"{path}[{i}]"):
                return changed
    elif a != b:
        return path + " (value)"
    return None


def cases(ids, groups, image_ids):
    yield "overview", "/api/overview"
    yield "remote-state", "/api/remote/state"
    yield "recorded-balances", "/api/balances"
    for mid in image_ids:
        yield f"original/{mid}", f"/api/image?id={mid}"
        yield f"thumbnail/{mid}", f"/api/image?id={mid}&variant=thumb"
    yield "orphan-image", "/api/image?id=-1"
    yield "settings", "/api/settings"
    yield "settings-with-key-files", "/api/settings"
    yield "workbench", "/"
    ui = config.bundle_dir() / "ui"
    for asset in sorted(p for p in ui.rglob("*") if p.is_file()):
        target = "/" + asset.relative_to(ui).as_posix()
        yield "resource" + target, target + "?v=4a2558d"
    yield "absent-resource", "/missing-static-file.css"
    for qid in ids:
        yield f"detail/{qid}", f"/api/question?id={qid}"
        yield f"timeline/{qid}", f"/api/events?question={qid}&limit=10"
    for i, group in enumerate(groups):
        yield f"group-list/{i}", "/api/questions?" + urlencode({"group": group, "view": "summary", "limit": 15})
        yield f"group-events/{i}", "/api/events?" + urlencode({"group": group, "limit": 10})
    for state in ("SENT", "READY,SENDING,ANSWERING", "SKIPPED", "IGNORED"):
        yield f"list/{state}", "/api/questions?" + urlencode({"status": state, "limit": 30})
    for word in ("追问", "A + B", "作文", "🌱", "习题?"):
        yield f"search/{word}", "/api/questions?" + urlencode({"q": word, "limit": 3, "view": "summary"})
    for name, path in [
        ("events-filter", "/api/events?level=WARN&limit=2"),
        ("missing", "/api/question?id=-1"), ("no-id", "/api/question"),
        ("invalid", "/api/question?id=bad"), ("empty-limit", "/api/questions?limit="),
        ("log", "/api/log"), ("log-one", "/api/log?lines=1"), ("log-all", "/api/log?lines=0"),
        ("log-skip", "/api/log?lines=-2"), ("repeated", "/api/questions?limit=2&limit=1"),
    ]:
        yield name, path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--history-db", required=True, type=Path)
    parser.add_argument("--question", type=int, nargs="+")
    parser.add_argument("--rounds", type=int, default=3)
    opts = parser.parse_args()
    if opts.rounds < 1:
        parser.error("--rounds must be positive")
    source = opts.history_db.resolve()
    with TemporaryDirectory() as temp:
        home = Path(temp)
        db_path = home / "autopilot.db"
        copy_database(source, db_path)
        with closing(sqlite3.connect(db_path)) as db:
            ids = opts.question or [n for n, in db.execute("SELECT id FROM questions ORDER BY id")]
            groups = [s for s, in db.execute("SELECT DISTINCT group_name FROM questions ORDER BY group_name")]
            thumb_dir = home / "thumbs"
            thumb_dir.mkdir()
            for mid, in db.execute("SELECT id FROM messages"):
                thumb = source.parent / "thumbs" / f"{mid}.png"
                if thumb.is_file():
                    shutil.copyfile(thumb, thumb_dir / thumb.name)
            samples = db.execute("SELECT id FROM messages WHERE kind='image' AND question_id IS NOT NULL ORDER BY id").fetchall()
            image_ids = list(dict.fromkeys(mid for mid, in samples[:3]+samples[-5:]))
            # Use original receipt contents and timestamps with isolated account fingerprints.
            for provider,temporary_key in (("u2","tp-private-shadow-000"),("youdao","local-shadow-app")):
                row = db.execute("SELECT value FROM kv WHERE key=?",("balance:"+provider,)).fetchone()
                if row:
                    receipt=json.loads(row[0])
                    receipt["account"]=sha256(temporary_key.encode()).hexdigest()
                    db.execute("UPDATE kv SET value=? WHERE key=?",(json.dumps(receipt,ensure_ascii=False),"balance:"+provider))
            db.commit()
        # Source config has user-facing settings. Credentials are separate files and stay on the host.
        path = source.parent / "config.json"
        values = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        (home / "config.json").write_text(json.dumps(values), encoding="utf-8")
        millis = int(time.time()*1000)
        (home / "shadow-runtime.json").write_text(json.dumps({
            "millis":millis, "started_at":datetime.fromtimestamp(millis/1000).astimezone().isoformat(timespec="seconds"),
            "health":{}
        }),encoding="utf-8")
        for f in [source.parent / "heartbeat", *source.parent.glob("usage-????-??.jsonl")]:
            if f.is_file():
                shutil.copy2(f, home / f.name)
        live_log = source.parent / "autopilot.log"
        if live_log.is_file():
            with live_log.open("rb") as src:
                src.seek(max(0, src.seek(0, 2) - 400_000))
                (home / "autopilot.log").write_bytes(src.read())
        paths = list(cases(ids, groups, image_ids))
        with patch.dict(os.environ,DEEPSEEK_API_KEY="",UNISOUND_API_KEY="",YOUDAO_ERASE_APP_KEY="",YOUDAO_ERASE_APP_SECRET=""), reference(home) as original, native(home, opts.executable.resolve()) as (candidate, native_pid):
            for number in range(1, opts.rounds + 1):
                signatures = sha256()
                codes = Counter()
                changed = []
                for name, target in paths:
                    if name == "recorded-balances":
                        (home / "u2.key").write_text("tp-private-shadow-000",encoding="utf-8")
                        (home / "youdao.key").write_text('{"app_key":"local-shadow-app","app_secret":"ignored"}',encoding="utf-8")
                    if name == "settings-with-key-files":
                        for filename in ("u2.key","deepseek.key","mail.key"):
                            (home / filename).write_text("local-placeholder-0000",encoding="utf-8")
                        (home / "youdao.key").write_text('{"app_key":"local-key","app_secret":"ignored"}',encoding="utf-8")
                    expected = get(original, target)
                    try:
                        actual = get(candidate, target)
                    except Exception as exc:
                        exc.add_note("Native HTTP case " + name)
                        raise
                    if target == "/api/settings":
                        for side, exe, frozen in ((expected, Path(sys.executable),False),(actual,opts.executable,True)):
                            body = side["payload"]
                            if side["status"]!=200 or not Path(body["executable"]).samefile(exe) or body["frozen"] is not frozen:
                                raise ValueError("incorrect settings execution environment")
                            body.update(executable="<verified-own-executable>",frozen="<verified-build-type>")
                    if target == "/api/overview":
                        for side, pid in ((expected,os.getpid()),(actual,native_pid)):
                            if side["status"]!=200 or side["payload"]["service"]["pid"]!=pid:
                                raise ValueError("incorrect overview service identity")
                            side["payload"]["service"]["pid"]="<verified-service-pid>"
                    if name == "settings-with-key-files":
                        for filename in ("u2.key","deepseek.key","mail.key","youdao.key"):
                            (home / filename).unlink()
                    if name == "recorded-balances":
                        for filename in ("u2.key","youdao.key"):
                            (home / filename).unlink()
                    codes[expected["status"]] += 1
                    signatures.update(digest(expected).encode("ascii"))
                    if field := difference(expected, actual):
                        changed.append((name, field))
                print(f"round {number}: {len(paths)} requests on each server; {len(ids)} tickets; "
                      f"HTTP {dict(codes)}; {len(changed)} differences; {signatures.hexdigest()}", flush=True)
                if changed:
                    raise SystemExit(f"First differing fields: {changed[:16]}")


if __name__ == "__main__":
    main()
