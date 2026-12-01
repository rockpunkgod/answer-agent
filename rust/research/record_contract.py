"""Record stable signatures of the reference CLI, database and HTTP boundary."""
import argparse
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from helpdesk.autopilot import config, service


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return sha256(raw).hexdigest()


def copy_database(source, target):
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
        with closing(sqlite3.connect(target)) as writer:
            reader.backup(writer, pages=128)


def cli_cases(home, command, port):
    env = dict(os.environ, ANSWER_AUTOPILOT_HOME=str(home), PYTHONIOENCODING="utf-8",
               PYTHONDONTWRITEBYTECODE="1", NO_PROXY="127.0.0.1,localhost", DEEPSEEK_API_KEY="")
    cases = [
        ("status-initial", ["status"]), ("pause", ["pause"]), ("status-paused", ["status"]),
        ("enable", ["enable", "迁移校验🌱"]), ("status-enabled", ["status"]),
        ("disable", ["disable", "迁移校验🌱"]), ("resume", ["resume"]), ("status-final", ["status"]),
        ("missing-group", ["enable"]),
    ]
    recorded = {}
    for label, args in cases:
        result = subprocess.run([*command, *args], capture_output=True, text=True, encoding="utf-8",
                                cwd=ROOT, env=env, timeout=20)
        if result.returncode != (2 if label == "missing-group" else 0):
            raise RuntimeError(f"{label} returned {result.returncode}")
        output = result.stdout
        if args[0] == "status":
            output = json.loads(output)
            if Path(output["home"]) != home or output["page"] != f"http://127.0.0.1:{port}/":
                raise ValueError("CLI did not use the isolated directory and port")
            if output["service"] or output["deepseek_key"]:
                raise ValueError("CLI reported an unexpected running service or configured provider key")
            output.update(home="<isolated-home>", page="http://127.0.0.1:<isolated-port>/")
        elif label in ("enable", "disable"):
            output = json.loads(output)
        recorded["cli/" + label] = digest([result.returncode, output, result.stderr])
    return recorded


def http_cases(api, ids):
    cases = [
        ("workbench", "GET", "/", 200, None),
        ("question-summaries", "GET", "/api/questions?view=summary&limit=5", 200, None),
        ("skip-filter", "GET", "/api/questions?status=SKIPPED&limit=5", 200, None),
        ("events", "GET", "/api/events?limit=5", 200, None),
        ("missing-question", "GET", "/api/question?id=-1", 400, None),
        ("unknown-get", "GET", "/api/not-a-route", 404, None),
        ("unknown-post", "POST", "/api/not-a-route", 404, b"{}"),
        ("wrong-body", "POST", "/api/question/action", 400, b"[]"),
    ]
    cases.extend((f"question-{qid}", "GET", f"/api/question?id={qid}", 200, None) for qid in ids)
    result = {}
    with ThreadingHTTPServer(("127.0.0.1", 0), service.make_handler(api)) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for label, method, path, expected, body in cases:
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=15)) as conn:
                    conn.request(method, path, body)
                    response = conn.getresponse()
                    data = response.read()
                    if response.status != expected or len(data) != int(response.getheader("Content-Length")):
                        raise ValueError(f"unexpected response for {label}: {response.status}")
                    headers = {key: response.getheader(key) for key in
                               ("Content-Type", "Cache-Control", "X-Frame-Options", "Cross-Origin-Resource-Policy")}
                    payload = json.loads(data) if "json" in headers["Content-Type"] else sha256(data).hexdigest()
                    result["http/" + label] = digest([response.status, headers, payload])
        finally:
            server.shutdown()
            thread.join()
    return result


def run(snapshot, thumbs, ids, command):
    with TemporaryDirectory() as directory, closing(socket.socket()) as reserved:
        home = Path(directory)
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
        if snapshot is not None:
            copy_database(snapshot, home / "autopilot.db")
            (home / "thumbs").mkdir()
            for thumb in thumbs.iterdir():
                (home / "thumbs" / thumb.name).write_bytes(thumb.read_bytes())
        (home / "config.json").write_text(json.dumps({"web_port": port}), encoding="utf-8")
        result = cli_cases(home, command, port)
        with closing(sqlite3.connect(home / "autopilot.db")) as db:
            names = db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name").fetchall()
            for (name,) in names:
                result["schema/" + name] = digest(db.execute("SELECT * FROM pragma_table_info(?)", (name,)).fetchall())
            result["schema/indexes"] = digest(db.execute(
                "SELECT tbl_name, name, sql FROM sqlite_schema WHERE type='index' ORDER BY tbl_name,name"
            ).fetchall())
            result["state/groups"] = digest(db.execute("SELECT * FROM groups ORDER BY rowid").fetchall())
            result["state/paused"] = digest(db.execute("SELECT value FROM kv WHERE key='paused'").fetchone())
            result["state/journal"] = digest(db.execute("PRAGMA journal_mode").fetchone())
        # Mount only the original request handler. No worker, supervisor thread, keeper or notifier is started.
        api = service.Api(config.load(home), None, [None])
        try:
            result.update(http_cases(api, ids))
        finally:
            api.store.db.close()
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-db", type=Path)
    parser.add_argument("--question", type=int, nargs="+", default=[])
    parser.add_argument("--candidate-cli", type=Path, help="also compare an isolated compatible CLI executable")
    parser.add_argument("--out", type=Path, help="write per-case digests; contains no response bodies")
    args = parser.parse_args()
    if bool(args.history_db) != bool(args.question):
        parser.error("provide --history-db and --question together")
    reference = [sys.executable, "-m", "helpdesk.autopilot"]
    with TemporaryDirectory() as directory:
        frozen = None
        thumbs = Path(directory, "thumbs")
        if args.history_db:
            frozen = Path(directory, "frozen.db")
            copy_database(args.history_db, frozen)
            thumbs.mkdir()
            with closing(sqlite3.connect(frozen)) as db:
                for qid in args.question:
                    if not db.execute("SELECT 1 FROM questions WHERE id=?", (qid,)).fetchone():
                        raise ValueError(f"missing reference question {qid}")
                    for (mid,) in db.execute("SELECT id FROM messages WHERE question_id=?", (qid,)):
                        source = args.history_db.parent / "thumbs" / f"{mid}.png"
                        if source.is_file():
                            (thumbs / source.name).write_bytes(source.read_bytes())
        first = run(frozen, thumbs, args.question, reference)
        second = run(frozen, thumbs, args.question, reference)
        if mismatch := [k for k in first if first[k] != second[k]]:
            raise SystemExit(f"Reference changed across runs: {mismatch}")
        if not args.history_db:
            golden = json.loads(Path(__file__).with_name("contract-empty.json").read_text(encoding="utf-8"))
            if golden != first:
                changed = sorted(k for k in golden.keys() | first.keys() if golden.get(k) != first.get(k))
                raise SystemExit(f"Reference differs from 4a2558d: {changed}")
        print(f"Reference matches twice: {len(first)} signatures, SHA256 {digest(first)}")
        if args.out:
            args.out.write_text(json.dumps(first, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if args.candidate_cli:
            candidate = run(frozen, thumbs, args.question, [str(args.candidate_cli.resolve())])
            changed = [k for k in first if first[k] != candidate[k]]
            if changed:
                raise SystemExit(f"Candidate CLI or database state differs in: {changed}")
            print("Candidate CLI and database match. HTTP was served by the reference handler in both runs.")


if __name__ == "__main__":
    main()
