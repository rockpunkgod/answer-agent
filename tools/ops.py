#!/usr/bin/env python3
"""Standardized release packaging, preflight check, safe update, rollback & rehearsal.

Protects production continuity:
- Never mutates production without explicit `--confirm-deploy` / `--confirm-rollback`.
- Refuses formal packaging from a dirty working tree (checks unstaged, staged & untracked files)
  and independently verifies the compiled binary's `version` output against the clean HEAD.
- Verifies SHA-256 package manifest & quality gate report before touching installed files.
- Checks in-flight tickets, delivery_pending/review locks, remote takeover, and duty window.
- Pauses and stops service cleanly (waiting for both port release and process exe unlock) BEFORE
  taking the quiescent SQLite Online Backup, and restores the prior pause state on completion.
- Automatically rolls back if post-update health check fails.
- Normal production rollback preserves the latest live database and rolls back only compatible
  program binaries. Database restore is restricted to independently authorized disaster recovery
  (`--disaster-restore-auth` + `--acknowledge-irreversible-external-sends`) and compares full
  ticket states, send ledgers/receipts, read boundaries, messages, and events (never just max IDs).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.request import ProxyHandler, Request, build_opener

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
from _toolchain import git_info, privacy_scan  # noqa: E402
import metrics  # noqa: E402

SCHEMA_VERSION = 1
CONFIG_VERSION = 1
PROXY_ENV_DROP = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
ACTIVE_STATUSES = (
    "COLLECTING",
    "READY",
    "CLASSIFYING",
    "NEEDS_CONTEXT",
    "CLASSIFIED",
    "ANSWERING",
    "ANSWERED",
    "SENDING",
)
FORBIDDEN_PACK_EXTS = (".py", ".pyc", ".pyd", ".pyw", ".key", ".db", ".log")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def dir_manifest(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): sha256_file(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != "release-manifest.json"
    }


def backup_sqlite(source: Path, dest: Path) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    uri = source.resolve().as_uri()
    last_err: Exception | None = None
    for q in ("?mode=ro", "?mode=ro&immutable=1"):
        try:
            with closing(sqlite3.connect(uri + q, uri=True, timeout=10)) as src:
                with closing(sqlite3.connect(dest)) as dst:
                    src.backup(dst)
            return sha256_file(dest)
        except sqlite3.OperationalError as err:
            last_err = err
    raise RuntimeError(f"SQLite online backup failed: {last_err}")


def clean_process_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.casefold() not in PROXY_ENV_DROP}
    env["ANSWER_AUTOPILOT_HOME"] = str(home)
    return env


def http_json(port: int, path: str, body: dict[str, Any] | None = None, timeout: float = 5.0) -> Any:
    opener = build_opener(ProxyHandler({}))
    req = Request(
        f"http://127.0.0.1:{port}/{path.lstrip('/')}",
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={} if body is None else {"Content-Type": "application/json"},
    )
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw) if "json" in resp.headers.get("Content-Type", "") else raw


def port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def wait_for_port_closed(port: int, timeout_s: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not port_open(port):
            return True
        time.sleep(0.25)
    return not port_open(port)


def wait_for_exe_unlocked(exe_path: Path, timeout_s: float = 15.0) -> bool:
    """Confirm no running process (supervisor or worker) holds an active image lock on exe_path."""
    if not exe_path.is_file() or os.name != "nt":
        return True
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with exe_path.open("r+b"):
                return True
        except PermissionError:
            time.sleep(0.25)
        except OSError:
            time.sleep(0.25)
    try:
        with exe_path.open("r+b"):
            return True
    except OSError:
        return False


def verify_binary_version(exe_path: Path, expected: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [str(exe_path), "version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"二进制 version 身份校验失败 (exit {proc.returncode}): {proc.stderr.strip()}")
    payload = json.loads(proc.stdout)
    if (
        payload.get("version") != expected.get("version")
        or payload.get("git_sha") != expected.get("git_sha")
        or bool(payload.get("git_dirty")) != bool(expected.get("git_dirty"))
    ):
        raise RuntimeError(
            f"二进制版本身份与当前源码/清单不一致（可能命中过期增量构建缓存）: binary={payload}, expected="
            f"{{version={expected.get('version')}, git_sha={expected.get('git_sha')}, git_dirty={expected.get('git_dirty')}}}"
        )
    return payload


def resolve_backup_install_dir(backup_dir: Path) -> Path:
    """Support both `ops.py backup` directories (`<dir>/install`) and flat rollback directories."""
    nested = backup_dir / "install"
    if nested.is_dir() and (backup_dir / "backup-meta.json").is_file():
        return nested
    return backup_dir


def inspect_database(db_path: Path) -> dict[str, Any]:
    conn = metrics.open_readonly_db(db_path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        active = conn.execute(
            f"SELECT id, status FROM questions WHERE status IN ({','.join('?' for _ in ACTIVE_STATUSES)})",
            ACTIVE_STATUSES,
        ).fetchall()
        pending = conn.execute(
            """SELECT kv.key, coalesce(q.status, '') FROM kv
               LEFT JOIN questions q ON q.id = cast(substr(kv.key, instr(kv.key, ':') + 1) AS INTEGER)
               WHERE (kv.key LIKE 'delivery_pending:%' OR kv.key LIKE 'review:%')
                 AND coalesce(q.status, '') NOT IN ('SENT', 'SKIPPED', 'IGNORED', 'HUMAN')"""
        ).fetchall()
        takeover_row = conn.execute("SELECT value FROM kv WHERE key='remote:takeover'").fetchone()
        takeover_active = False
        if takeover_row and takeover_row[0]:
            try:
                holder = json.loads(takeover_row[0])
                takeover_active = bool(holder) and (time.time() - float(holder.get("seen", 0))) <= 45.0
            except (ValueError, TypeError):
                pass
        ledgers = conn.execute("SELECT key, value FROM kv WHERE key LIKE 'send_ledger:%'").fetchall()
        ledger_errors: list[str] = []
        ledger_entries = 0
        ledger_max_id = 0
        for k, v in ledgers:
            try:
                parsed = json.loads(v)
                if not isinstance(parsed, list):
                    ledger_errors.append(f"{k}: not a list")
                else:
                    ledger_entries += len(parsed)
                    for item in parsed:
                        if isinstance(item, dict) and isinstance(item.get("id"), int):
                            ledger_max_id = max(ledger_max_id, item["id"])
            except json.JSONDecodeError as err:
                ledger_errors.append(f"{k}: invalid JSON ({err})")
        groups = {r[0]: r[1] for r in conn.execute("SELECT name, enabled FROM groups").fetchall()}
        max_qid = conn.execute("SELECT coalesce(max(id), 0) FROM questions").fetchone()[0]
        max_mid = conn.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0]
        sent_count = conn.execute("SELECT count(*) FROM questions WHERE status='SENT'").fetchone()[0]
        return {
            "integrity": integrity,
            "active_tickets": [[r[0], r[1]] for r in active],
            "pending_locks": [[r[0], r[1]] for r in pending],
            "remote_takeover_active": takeover_active,
            "ledger_entries": ledger_entries,
            "ledger_max_id": ledger_max_id,
            "ledger_errors": ledger_errors,
            "groups_count": len(groups),
            "groups_hash": hashlib.sha256(json.dumps(groups, sort_keys=True).encode("utf-8")).hexdigest()[:16],
            "max_question_id": max_qid,
            "max_message_id": max_mid,
            "sent_questions_count": sent_count,
        }
    finally:
        conn.close()


def preflight_check(home: Path, install_dir: Path | None = None, *, allow_during_duty: bool = False) -> dict[str, Any]:
    db_path = home / "autopilot.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"数据库不存在: {db_path}")
    cfg = metrics.load_config(home, None)
    db_info = inspect_database(db_path)

    now = datetime.now(timezone.utc)
    in_duty_now = bool(metrics.duty_intervals(now, now + timedelta(seconds=1), cfg))
    build_txt = None
    installed_manifest = None
    if install_dir and install_dir.is_dir():
        bt = install_dir / "BUILD.txt"
        if bt.is_file():
            build_txt = bt.read_text(encoding="utf-8", errors="replace").strip()
        rm = install_dir / "release-manifest.json"
        if rm.is_file():
            installed_manifest = json.loads(rm.read_text(encoding="utf-8"))

    blockers: list[str] = []
    warnings: list[str] = []
    if db_info["integrity"] != "ok":
        blockers.append(f"数据库完整性检查失败: {db_info['integrity']}")
    if db_info["active_tickets"]:
        blockers.append(f"存在在途工单: {db_info['active_tickets']}")
    if db_info["pending_locks"]:
        blockers.append(f"存在未结算发送/复核锁: {db_info['pending_locks']}")
    if db_info["remote_takeover_active"]:
        blockers.append("当前存在活跃手机远程接管")
    if db_info["ledger_errors"]:
        blockers.append(f"发送账本校验异常: {db_info['ledger_errors']}")
    if in_duty_now and not allow_during_duty:
        warnings.append("当前处于值守时段，建议在非值守窗口或确认空闲后执行更新（或传 --allow-during-duty）")

    return {
        "ready": len(blockers) == 0,
        "blockers": blockers,
        "warnings": warnings,
        "in_duty_now": in_duty_now,
        "installed_build_txt": build_txt,
        "installed_version": installed_manifest.get("version") if isinstance(installed_manifest, dict) else None,
        "installed_schema_version": (
            installed_manifest.get("schema_version") if isinstance(installed_manifest, dict) else SCHEMA_VERSION
        ),
        "database": db_info,
        "config_sha256": sha256_file(home / "config.json") if (home / "config.json").is_file() else None,
    }


def package_release(
    binary: Path,
    out_dir: Path,
    *,
    runtime_root: Path | None = None,
    test_report: Path | None = None,
    allow_unverified_dev: bool = False,
    irreversible_schema: bool = False,
    repo_override: dict[str, Any] | None = None,
    verify_binary_identity: bool = True,
) -> dict[str, Any]:
    if not binary.is_file():
        raise FileNotFoundError(f"二进制文件不存在: {binary}")

    repo = dict(repo_override) if repo_override is not None else git_info()
    git_dirty = bool(repo.get("git_dirty"))
    dirty_details = repo.get("dirty_details") or {}
    if git_dirty and not allow_unverified_dev:
        raise RuntimeError(
            "工作区存在未提交改动（git_dirty=true，"
            f"staged={len(dirty_details.get('staged', []))}, "
            f"unstaged={len(dirty_details.get('unstaged', []))}, "
            f"untracked={len(dirty_details.get('untracked', []))}），"
            "正式发布包必须绑定干净的可复现源码提交；本地调试请显式传 --allow-unverified-dev（产物将标为 dev-only 且禁止部署）。"
        )

    if verify_binary_identity and not allow_unverified_dev:
        verify_binary_version(binary, repo)

    report_meta: dict[str, Any] | None = None
    if test_report:
        if not test_report.is_file():
            raise FileNotFoundError(f"测试报告不存在: {test_report}")
        rep = json.loads(test_report.read_text(encoding="utf-8"))
        gate_ok = bool(rep.get("automated_passed", rep.get("passed")))
        if not gate_ok:
            raise RuntimeError(f"质量门禁未通过，拒绝打包: {test_report}")
        report_meta = {
            "path": test_report.as_posix(),
            "tier": rep.get("tier"),
            "verdict": rep.get("verdict"),
            "automated_passed": gate_ok,
            "full_release_accepted": bool(rep.get("full_release_accepted", False)),
            "sha256": sha256_file(test_report),
        }
    elif not allow_unverified_dev:
        raise RuntimeError("正式打包必须提供已通过的 --test-report（本地调试可显式传 --allow-unverified-dev）")

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    exe_name = "AnswerAutopilot.exe" if binary.suffix.lower() == ".exe" or os.name == "nt" else "AnswerAutopilot"
    shutil.copy2(binary, out_dir / exe_name)

    # Copy repository static runtime assets under _internal/helpdesk/autopilot and tools/u2-quota-sync.
    shutil.copytree(REPO_ROOT / "helpdesk" / "autopilot", out_dir / "_internal" / "helpdesk" / "autopilot", dirs_exist_ok=True)
    shutil.copytree(REPO_ROOT / "tools" / "u2-quota-sync", out_dir / "_internal" / "tools" / "u2-quota-sync", dirs_exist_ok=True)

    # Optional native runtime DLLs & ONNX models from existing installation or staging root.
    if runtime_root and runtime_root.is_dir():
        for rel in (
            "opencv_world4130.dll",
            "_internal/onnxruntime/capi/onnxruntime.dll",
            "_internal/onnxruntime/capi/onnxruntime_providers_shared.dll",
            "_internal/rapidocr/models",
            "_internal/helpdesk/autopilot/skills",
        ):
            src = runtime_root / rel
            dst = out_dir / rel
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            elif src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

    built_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sha_tag = f"{repo['git_sha']}-dirty" if git_dirty else str(repo["git_sha"])
    display_version = str(repo.get("display_version") or f"{repo['version']}+{sha_tag}")
    (out_dir / "BUILD.txt").write_text(
        f"{repo['version']} ({sha_tag}) Rust {built_at}\n",
        encoding="utf-8",
        newline="\n",
    )

    files = dir_manifest(out_dir)
    forbidden = [p for p in files if p.lower().endswith(FORBIDDEN_PACK_EXTS)]
    if forbidden:
        raise RuntimeError(f"发布包中检测到禁止打包文件: {forbidden}")
    priv = privacy_scan(out_dir, check_git_files=False)
    if not priv["passed"]:
        raise RuntimeError(f"发布包未通过隐私与密钥门禁: {priv['findings'][:10]}")

    dev_only = (report_meta is None) or git_dirty
    arch = platform.machine() or os.environ.get("PROCESSOR_ARCHITECTURE") or "unknown"
    manifest_doc = {
        "manifest_version": 1,
        "version": repo["version"],
        "display_version": display_version,
        "git_sha": repo["git_sha"],
        "git_dirty": git_dirty,
        "build_time": built_at,
        "target_platform": f"{platform.system().lower()}-{arch.lower()}",
        "schema_version": SCHEMA_VERSION,
        "config_version": CONFIG_VERSION,
        "irreversible_schema_migration": irreversible_schema,
        "dev_only": dev_only,
        "binary": exe_name,
        "binary_sha256": files[exe_name],
        "test_report": report_meta,
        "file_count": len(files),
        "files": files,
    }
    (out_dir / "release-manifest.json").write_text(
        json.dumps(manifest_doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest_doc


def verify_package(pkg_dir: Path) -> dict[str, Any]:
    mf_path = pkg_dir / "release-manifest.json"
    if not mf_path.is_file():
        raise FileNotFoundError(f"缺少 release-manifest.json: {pkg_dir}")
    manifest_doc = json.loads(mf_path.read_text(encoding="utf-8"))
    actual = dir_manifest(pkg_dir)
    expected = manifest_doc.get("files")
    if actual != expected:
        missing = sorted(set(expected or {}) - set(actual))
        extra = sorted(set(actual) - set(expected or {}))
        changed = sorted(k for k in set(actual) & set(expected or {}) if actual[k] != expected[k])
        raise RuntimeError(f"发布包完整性校验失败: missing={missing}, extra={extra}, changed={changed}")
    return manifest_doc


def create_backup(home: Path, install_dir: Path, backup_root: Path) -> dict[str, Any]:
    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = backup_root / f"backup-{stamp}"
    suffix = 1
    while dest.exists():
        dest = backup_root / f"backup-{stamp}-{suffix}"
        suffix += 1
    dest.mkdir(parents=True, exist_ok=False)

    db_sha = backup_sqlite(home / "autopilot.db", dest / "autopilot.db") if (home / "autopilot.db").is_file() else None
    cfg_sha = None
    if (home / "config.json").is_file():
        shutil.copy2(home / "config.json", dest / "config.json")
        cfg_sha = sha256_file(dest / "config.json")
    bin_dir = dest / "install"
    if install_dir.is_dir():
        shutil.copytree(install_dir, bin_dir)

    meta = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "home": str(home),
        "install_dir": str(install_dir),
        "db_backup": str(dest / "autopilot.db") if db_sha else None,
        "db_sha256": db_sha,
        "config_sha256": cfg_sha,
        "install_backup": str(bin_dir) if bin_dir.is_dir() else None,
        "schema_version": SCHEMA_VERSION,
    }
    (dest / "backup-meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return meta


def check_rollback_safety(current_manifest: dict[str, Any] | None, target_manifest: dict[str, Any] | None, restore_db: Path | None) -> bool:
    """Return True if schema is incompatible (requiring disaster DB restore), False if binary-only rollback is safe."""
    cur_schema = int((current_manifest or {}).get("schema_version") or SCHEMA_VERSION)
    tgt_schema = int((target_manifest or {}).get("schema_version") or SCHEMA_VERSION)
    irreversible = bool((current_manifest or {}).get("irreversible_schema_migration"))
    incompatible = cur_schema > tgt_schema or irreversible
    if incompatible and restore_db is None:
        raise RuntimeError(
            f"检测到不可逆数据库迁移（current schema={cur_schema}, target schema={tgt_schema}, "
            f"irreversible={irreversible}），禁止仅替换旧二进制回滚！需走独立授权的灾难恢复流程并提供 --restore-db <备份库>。"
        )
    return incompatible


def _snapshot_db_state(db_path: Path) -> dict[str, Any]:
    conn = metrics.open_readonly_db(db_path)
    try:
        q_rows = conn.execute(
            """SELECT id, coalesce(status, ''), coalesce(ack_state, ''), coalesce(ack_at, 0),
                      coalesce(sent_segments, 0), coalesce(sent_at, ''), coalesce(updated_at, 0),
                      coalesce(attempts, 0)
               FROM questions ORDER BY id"""
        ).fetchall()
        questions = {
            int(r[0]): {
                "status": str(r[1]),
                "ack_state": str(r[2]),
                "ack_at": float(r[3]),
                "sent_segments": int(r[4]),
                "sent_at": str(r[5]),
                "updated_at": float(r[6]),
                "attempts": int(r[7]),
            }
            for r in q_rows
        }

        kv_rows = conn.execute(
            """SELECT key, coalesce(value, '') FROM kv
               WHERE key LIKE 'send_ledger%'
                  OR key LIKE 'sent_answer_receipts:%'
                  OR key LIKE 'delivery_pending:%'
                  OR key LIKE 'delivery_confirmed:%'
                  OR key LIKE 'delivery_retry:%'
                  OR key LIKE 'delivered_before:%'
                  OR key LIKE 'read_boundary:%'
               ORDER BY key"""
        ).fetchall()
        kv_hashes = {
            str(r[0]): hashlib.sha256(str(r[1]).encode("utf-8")).hexdigest()[:16]
            for r in kv_rows
        }

        msg_count, msg_max_id = conn.execute("SELECT count(*), coalesce(max(id), 0) FROM messages").fetchone()
        self_sent_msgs = conn.execute(
            "SELECT count(*), coalesce(max(id), 0) FROM messages WHERE side='right' AND role='self'"
        ).fetchone()
        ev_count, ev_max_id = conn.execute("SELECT count(*), coalesce(max(id), 0) FROM events").fetchone()

        digest_src = json.dumps(
            {
                "questions": questions,
                "kv_hashes": kv_hashes,
                "messages": [msg_count, msg_max_id, self_sent_msgs[0], self_sent_msgs[1]],
                "events": [ev_count, ev_max_id],
            },
            sort_keys=True,
        ).encode("utf-8")
        return {
            "questions": questions,
            "kv_hashes": kv_hashes,
            "msg_count": int(msg_count),
            "msg_max_id": int(msg_max_id),
            "self_sent_msg_count": int(self_sent_msgs[0]),
            "self_sent_msg_max_id": int(self_sent_msgs[1]),
            "ev_count": int(ev_count),
            "ev_max_id": int(ev_max_id),
            "digest": hashlib.sha256(digest_src).hexdigest()[:20],
        }
    finally:
        conn.close()


def compare_db_states(live_db: Path, restore_db: Path) -> dict[str, Any]:
    """Deeply compare live DB vs backup DB across ticket states, send ledgers/receipts,
    read boundaries, messages, and events — never relying only on max IDs or row counts."""
    bak = _snapshot_db_state(restore_db)
    if not live_db.is_file():
        return {
            "identical": True,
            "has_irreversible_external_sends": False,
            "changes": [],
            "live_digest": None,
            "backup_digest": bak["digest"],
        }

    live = _snapshot_db_state(live_db)
    changes: list[str] = []
    irreversible = False

    bak_q = bak["questions"]
    live_q = live["questions"]
    new_qids = sorted(set(live_q) - set(bak_q))
    if new_qids:
        changes.append(f"新增工单 {len(new_qids)} 条（id 范围 {new_qids[0]}..{new_qids[-1]}）")
        if any(
            live_q[qid]["sent_segments"] > 0
            or live_q[qid]["ack_state"] == "SENT"
            or live_q[qid]["status"] == "SENT"
            for qid in new_qids
        ):
            irreversible = True

    removed_qids = sorted(set(bak_q) - set(live_q))
    if removed_qids:
        changes.append(f"线上缺失备份中工单 {len(removed_qids)} 条")

    status_changed: list[str] = []
    send_progressed: list[str] = []
    ack_progressed: list[str] = []
    meta_changed = 0
    for qid in sorted(set(live_q) & set(bak_q)):
        lq, bq = live_q[qid], bak_q[qid]
        if lq == bq:
            continue
        if lq["status"] != bq["status"]:
            status_changed.append(f"#{qid}:{bq['status']}->{lq['status']}")
            if lq["status"] in ("SENDING", "SENT"):
                irreversible = True
        if lq["sent_segments"] != bq["sent_segments"] or lq["sent_at"] != bq["sent_at"]:
            send_progressed.append(f"#{qid}:seg {bq['sent_segments']}->{lq['sent_segments']}")
            irreversible = True
        if lq["ack_state"] != bq["ack_state"] or lq["ack_at"] != bq["ack_at"]:
            ack_progressed.append(f"#{qid}:ack {bq['ack_state']}->{lq['ack_state']}")
            if lq["ack_state"] == "SENT" or lq["ack_at"] != bq["ack_at"]:
                irreversible = True
        if lq["updated_at"] != bq["updated_at"] or lq["attempts"] != bq["attempts"]:
            meta_changed += 1

    if status_changed:
        changes.append(f"已有工单状态推进（{', '.join(status_changed[:5])}{'…' if len(status_changed) > 5 else ''}）")
    if send_progressed:
        changes.append(f"已有工单分段发送进度变化（{', '.join(send_progressed[:5])}{'…' if len(send_progressed) > 5 else ''}）")
    if ack_progressed:
        changes.append(f"已有工单“收到”状态变化（{', '.join(ack_progressed[:5])}{'…' if len(ack_progressed) > 5 else ''}）")
    if meta_changed and not (status_changed or send_progressed or ack_progressed):
        changes.append(f"已有工单更新时间或重试次数变化（{meta_changed} 条）")

    # Compare exact KV hashes (catches 300-entry rolling-cap send_ledger rotation & receipt/boundary drift!).
    all_kv_keys = sorted(set(live["kv_hashes"]) | set(bak["kv_hashes"]))
    ledger_diff_keys: list[str] = []
    boundary_diff_keys: list[str] = []
    for key in all_kv_keys:
        if live["kv_hashes"].get(key) != bak["kv_hashes"].get(key):
            if key.startswith("read_boundary:"):
                boundary_diff_keys.append(key)
            else:
                ledger_diff_keys.append(key)
                if key.startswith(("send_ledger", "sent_answer_receipts:", "delivery_confirmed:", "delivery_pending:", "delivered_before:")):
                    irreversible = True

    if ledger_diff_keys:
        changes.append(f"发送账本/回执/发送锁内容已变更（{len(ledger_diff_keys)} 项，如 {ledger_diff_keys[0]}）")
    if boundary_diff_keys:
        changes.append(f"群已读游标 read_boundary 已推进（{len(boundary_diff_keys)} 个群）")

    if live["self_sent_msg_count"] != bak["self_sent_msg_count"] or live["self_sent_msg_max_id"] != bak["self_sent_msg_max_id"]:
        changes.append(
            f"已记录本账号群发送消息变化 (count {bak['self_sent_msg_count']}->{live['self_sent_msg_count']}, "
            f"max_id {bak['self_sent_msg_max_id']}->{live['self_sent_msg_max_id']})"
        )
        irreversible = True
    if live["msg_count"] != bak["msg_count"] or live["msg_max_id"] != bak["msg_max_id"]:
        changes.append(f"messages 表变化 (count {bak['msg_count']}->{live['msg_count']}, max_id {bak['msg_max_id']}->{live['msg_max_id']})")
    if live["ev_count"] != bak["ev_count"] or live["ev_max_id"] != bak["ev_max_id"]:
        changes.append(f"events 表变化 (count {bak['ev_count']}->{live['ev_count']}, max_id {bak['ev_max_id']}->{live['ev_max_id']})")

    return {
        "identical": len(changes) == 0 and live["digest"] == bak["digest"],
        "has_irreversible_external_sends": irreversible,
        "changes": changes,
        "live_digest": live["digest"],
        "backup_digest": bak["digest"],
    }


def check_live_db_restore_guard(
    live_db: Path,
    restore_db: Path,
    *,
    disaster_restore_auth: str | None = None,
    acknowledge_irreversible_external_sends: bool = False,
) -> dict[str, Any]:
    """Enforce disaster-recovery authorization and deep state-diff protection before any DB overwrite."""
    if not restore_db.is_file():
        raise FileNotFoundError(f"待恢复的备份数据库不存在: {restore_db}")
    bak = inspect_database(restore_db)
    if bak["integrity"] != "ok" or bak["ledger_errors"]:
        raise RuntimeError(f"备份数据库校验失败，拒绝恢复: integrity={bak['integrity']}, ledger_errors={bak['ledger_errors']}")

    auth_token = (disaster_restore_auth or "").strip()
    if len(auth_token) < 8:
        raise RuntimeError(
            "正常生产回滚默认保留最新数据库，仅回退兼容程序版本；数据库覆写属于特殊灾难恢复操作，"
            "必须提供独立授权凭据 --disaster-restore-auth <不少于8字符的工单/审批编号与原因>。"
        )

    diff = compare_db_states(live_db, restore_db)
    if not diff["identical"]:
        if not acknowledge_irreversible_external_sends:
            severity = "检测到已产生的不可逆外部群消息/发送状态变化" if diff["has_irreversible_external_sends"] else "检测到线上数据库状态与备份存在差异"
            raise RuntimeError(
                f"{severity}（{'；'.join(diff['changes'])}）。"
                "常规回滚禁止覆写线上数据库！已发进企业微信群的消息无法撤回，直接用旧库覆盖会抹去工单进度、"
                "send_ledger 与 read_boundary，引发重复答疑或丢单。若确属灾难恢复且已完成人工核对，"
                "必须同时显式传入 --disaster-restore-auth 与 --acknowledge-irreversible-external-sends。"
            )

    return {
        "authorized_disaster_restore": True,
        "disaster_restore_auth": auth_token,
        "acknowledged_irreversible_sends": bool(acknowledge_irreversible_external_sends),
        "state_diff": diff,
    }


def safe_restore_database(
    home: Path,
    restore_db: Path,
    *,
    disaster_restore_auth: str | None = None,
    acknowledge_irreversible_external_sends: bool = False,
) -> dict[str, Any]:
    live_db = home / "autopilot.db"
    guard = check_live_db_restore_guard(
        live_db,
        restore_db,
        disaster_restore_auth=disaster_restore_auth,
        acknowledge_irreversible_external_sends=acknowledge_irreversible_external_sends,
    )
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    pre_backup_path: Path | None = None
    pre_backup_sha: str | None = None
    if live_db.is_file():
        pre_backup_path = home / f"autopilot.db.pre-rollback-{stamp}"
        pre_backup_sha = backup_sqlite(live_db, pre_backup_path)
    for suffix in ("-wal", "-shm"):
        sidecar = home / f"autopilot.db{suffix}"
        if sidecar.exists():
            sidecar.unlink()
    shutil.copy2(restore_db, live_db)
    post = inspect_database(live_db)
    if post["integrity"] != "ok":
        raise RuntimeError(f"数据库恢复后完整性校验失败: {post['integrity']}")
    restored_sha = sha256_file(live_db)
    audit_path = home / f"disaster-restore-audit-{stamp}.json"
    audit_record = {
        "restored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "disaster_restore_auth": guard["disaster_restore_auth"],
        "acknowledged_irreversible_sends": guard["acknowledged_irreversible_sends"],
        "pre_rollback_backup": str(pre_backup_path) if pre_backup_path else None,
        "pre_rollback_sha256": pre_backup_sha,
        "restored_from": str(restore_db),
        "restored_sha256": restored_sha,
        "state_diff": guard["state_diff"],
    }
    audit_path.write_text(json.dumps(audit_record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return {
        "pre_rollback_backup": str(pre_backup_path) if pre_backup_path else None,
        "audit_receipt": str(audit_path),
        "restored_sha256": restored_sha,
        "guard": guard,
    }


def run_rehearsal() -> dict[str, Any]:
    """Isolated end-to-end rehearsal of preflight, packaging, dirty-tree rejection, tamper rejection,
    update failure rollback, irreversible schema guard, and post-update live DB overwrite guard."""
    with tempfile.TemporaryDirectory(prefix="aa-ops-rehearsal-") as tmp_str:
        tmp = Path(tmp_str)
        home = tmp / "home"
        home.mkdir()
        install_dir = tmp / "install"
        backup_root = tmp / "backups"

        # 1. Seed isolated SQLite DB & config.
        schema_sql = (REPO_ROOT / "rust" / "src" / "schema.sql").read_text(encoding="utf-8")
        db_path = home / "autopilot.db"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(schema_sql)
            conn.execute("INSERT INTO groups(name, enabled) VALUES('测试', 1)")
            conn.execute(
                "INSERT INTO questions(id,group_name,student,status,created_at,updated_at,sent_segments) VALUES(1,'测试','学生甲','SENDING','2026-12-01T10:00:00+09:00',1000.0,1)"
            )
            conn.execute(
                "INSERT INTO kv(key,value) VALUES('send_ledger:测试', ?)",
                [json.dumps([{"id": 1, "question_id": 1, "index": 0, "kind": "answer", "text": "段1"}])],
            )
            conn.commit()
        (home / "config.json").write_text(json.dumps({"groups": ["测试"], "duty_hours": ""}), encoding="utf-8")

        # 2. Preflight MUST block while a ticket is SENDING.
        pre_busy = preflight_check(home, install_dir, allow_during_duty=True)
        assert not pre_busy["ready"] and any("在途工单" in b for b in pre_busy["blockers"])

        # Mark ticket SENT -> preflight MUST pass.
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("UPDATE questions SET status='SENT' WHERE id=1")
            conn.commit()
        pre_ok = preflight_check(home, install_dir, allow_during_duty=True)
        assert pre_ok["ready"], f"expected ready preflight, got {pre_ok}"

        # 3. Formal packaging MUST reject dirty working tree (staged/unstaged/untracked); dev packaging MUST mark `-dirty`.
        gate_ok = tmp / "gate-pass.json"
        gate_ok.write_text(json.dumps({"tier": "L2", "passed": True, "automated_passed": True}), encoding="utf-8")
        fake_v1 = tmp / "v1.exe"
        fake_v1.write_bytes(b"MOCK-RUST-BIN-V1")
        dirty_repo = {
            "version": "1.1.0",
            "git_sha": "deadbeef1234",
            "git_branch": "main",
            "git_dirty": True,
            "dirty_details": {"staged": [], "unstaged": ["AGENTS.md"], "untracked": ["scratch.tmp"]},
        }
        clean_repo = {
            "version": "1.1.0",
            "git_sha": "deadbeef1234",
            "git_branch": "main",
            "git_dirty": False,
            "dirty_details": {"staged": [], "unstaged": [], "untracked": []},
        }

        dirty_blocked = False
        try:
            package_release(
                fake_v1,
                tmp / "pkg-dirty-refused",
                test_report=gate_ok,
                repo_override=dirty_repo,
                verify_binary_identity=False,
            )
        except RuntimeError:
            dirty_blocked = True
        assert dirty_blocked, "formal package from dirty tree must be refused"

        pkg_dev = tmp / "pkg-dirty-dev"
        mf_dev = package_release(
            fake_v1,
            pkg_dev,
            allow_unverified_dev=True,
            repo_override=dirty_repo,
            verify_binary_identity=False,
        )
        assert mf_dev["dev_only"] and mf_dev["git_dirty"] and "-dirty" in mf_dev["display_version"]
        assert "-dirty" in (pkg_dev / "BUILD.txt").read_text(encoding="utf-8")

        # Package clean v1 and install v1.
        pkg_v1 = tmp / "pkg-v1"
        mf_v1 = package_release(
            fake_v1,
            pkg_v1,
            test_report=gate_ok,
            repo_override=clean_repo,
            verify_binary_identity=False,
        )
        assert not mf_v1["dev_only"] and not mf_v1["git_dirty"]
        shutil.copytree(pkg_v1, install_dir)

        # 4. Tamper detection MUST fail verify_package.
        pkg_tampered = tmp / "pkg-tampered"
        shutil.copytree(pkg_v1, pkg_tampered)
        (pkg_tampered / mf_v1["binary"]).write_bytes(b"TAMPERED-BYTES")
        tamper_caught = False
        try:
            verify_package(pkg_tampered)
        except RuntimeError:
            tamper_caught = True
        assert tamper_caught, "tampered package must be rejected"

        # 5. Backup before v2 update (verify layout resolution), simulate failed v2 healthcheck -> restore v1 keeping live DB.
        bmeta = create_backup(home, install_dir, backup_root)
        backup_dir = Path(bmeta["install_backup"]).parent
        assert resolve_backup_install_dir(backup_dir) == Path(bmeta["install_backup"])

        fake_v2 = tmp / "v2.exe"
        fake_v2.write_bytes(b"MOCK-RUST-BIN-V2-BAD")
        pkg_v2 = tmp / "pkg-v2"
        mf_v2 = package_release(
            fake_v2,
            pkg_v2,
            test_report=gate_ok,
            repo_override=clean_repo,
            verify_binary_identity=False,
        )
        verify_package(pkg_v2)

        rollback_dir = tmp / "install.rollback-v1"
        failed_dir = tmp / "install.failed-v2"
        install_dir.rename(rollback_dir)
        shutil.copytree(pkg_v2, install_dir)
        install_dir.rename(failed_dir)
        rollback_dir.rename(install_dir)
        restored_mf = verify_package(install_dir)
        assert restored_mf["binary_sha256"] == mf_v1["binary_sha256"]
        assert inspect_database(db_path)["integrity"] == "ok"

        # 6. Irreversible schema migration guard MUST refuse binary-only rollback, then require disaster DB restore.
        mf_v3 = dict(mf_v2)
        mf_v3["schema_version"] = 2
        mf_v3["irreversible_schema_migration"] = True
        guard_triggered = False
        try:
            check_rollback_safety(mf_v3, mf_v1, restore_db=None)
        except RuntimeError:
            guard_triggered = True
        assert guard_triggered, "irreversible schema rollback without DB backup must be refused"
        assert check_rollback_safety(mf_v3, mf_v1, restore_db=Path(bmeta["db_backup"])) is True

        # 7. Deep state-diff DB restore guard: even with IDENTICAL max_question_id & IDENTICAL ledger length,
        # mutating an existing ticket's sent_segments/ack_state or rotating send_ledger content MUST block restore
        # unless independent disaster-recovery authorization + irreversible-send acknowledgement are both provided.
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("UPDATE questions SET sent_segments=2, ack_state='SENT', ack_at=1500.0 WHERE id=1")
            conn.execute(
                "UPDATE kv SET value=? WHERE key='send_ledger:测试'",
                [json.dumps([{"id": 1, "question_id": 1, "index": 1, "kind": "answer", "text": "段2已发"}])],
            )
            conn.commit()
        (home / "autopilot.db-wal").write_bytes(b"STALE-WAL-BYTES")
        (home / "autopilot.db-shm").write_bytes(b"STALE-SHM-BYTES")

        # 7a. No disaster auth -> refused.
        no_auth_blocked = False
        try:
            safe_restore_database(home, Path(bmeta["db_backup"]))
        except RuntimeError:
            no_auth_blocked = True
        assert no_auth_blocked, "DB restore without disaster auth must be refused"

        # 7b. Auth alone without acknowledging irreversible external sends -> still refused!
        no_ack_blocked = False
        try:
            safe_restore_database(
                home,
                Path(bmeta["db_backup"]),
                disaster_restore_auth="INC-REHEARSAL-001",
                acknowledge_irreversible_external_sends=False,
            )
        except RuntimeError as err:
            no_ack_blocked = "不可逆" in str(err)
        assert no_ack_blocked, "same-id/same-count ticket & ledger mutation must trigger irreversible send block"

        # 7c. Independent disaster auth + explicit irreversible-send acknowledgement -> pre-backup + audit receipt + WAL cleanup.
        dr_res = safe_restore_database(
            home,
            Path(bmeta["db_backup"]),
            disaster_restore_auth="INC-REHEARSAL-001",
            acknowledge_irreversible_external_sends=True,
        )
        assert dr_res["guard"]["authorized_disaster_restore"]
        assert dr_res["guard"]["state_diff"]["has_irreversible_external_sends"]
        assert dr_res["pre_rollback_backup"] and Path(dr_res["pre_rollback_backup"]).is_file()
        assert dr_res["audit_receipt"] and Path(dr_res["audit_receipt"]).is_file()
        assert not (home / "autopilot.db-wal").exists() and not (home / "autopilot.db-shm").exists()
        assert sha256_file(db_path) == bmeta["db_sha256"]

    return {
        "rehearsal_passed": True,
        "checks": [
            "preflight_blocks_in_flight_ticket",
            "preflight_passes_when_idle",
            "dirty_tree_refused_for_formal_package",
            "dev_package_marks_dirty_in_build_txt",
            "package_manifest_and_quality_gate",
            "tampered_package_rejected",
            "online_sqlite_backup_and_layout_resolution",
            "failed_update_quarantined_and_v1_restored_keeping_live_db",
            "irreversible_schema_rollback_guard_enforced",
            "deep_state_diff_blocks_same_id_or_ledger_mutation_until_disaster_auth",
        ],
    }


def _launch_service(exe: Path, home: Path, install_dir: Path) -> None:
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(
        [str(exe), "service"],
        env=clean_process_env(home),
        cwd=install_dir,
        creationflags=creation,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_worker_healthy(port: int, timeout_s: float = 25.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout_s
    ov: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        try:
            cand = http_json(port, "/api/overview", timeout=2.0)
            if isinstance(cand, dict):
                ov = cand
                svc = cand.get("service", {})
                if svc.get("worker_alive") and int(svc.get("worker_restarts") or 0) == 0:
                    return cand
        except Exception:
            pass
        time.sleep(0.5)
    return ov


def main() -> int:
    parser = argparse.ArgumentParser(description="Answer Autopilot release, update & rollback operations")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight", help="Check whether an instance is safe to update (read-only)")
    p_pre.add_argument("--home", required=True, type=Path)
    p_pre.add_argument("--install-dir", type=Path)
    p_pre.add_argument("--allow-during-duty", action="store_true")

    p_pkg = sub.add_parser("package", help="Assemble a verified release package with SHA-256 manifest")
    p_pkg.add_argument("--binary", required=True, type=Path)
    p_pkg.add_argument("--out-dir", required=True, type=Path)
    p_pkg.add_argument("--runtime-root", type=Path)
    p_pkg.add_argument("--test-report", type=Path)
    p_pkg.add_argument("--allow-unverified-dev", action="store_true")
    p_pkg.add_argument("--irreversible-schema", action="store_true")

    p_ver = sub.add_parser("verify-package", help="Verify release-manifest.json SHA-256 integrity")
    p_ver.add_argument("--package", required=True, type=Path)

    p_bak = sub.add_parser("backup", help="Online SQLite backup + config + install directory snapshot")
    p_bak.add_argument("--home", required=True, type=Path)
    p_bak.add_argument("--install-dir", required=True, type=Path)
    p_bak.add_argument("--backup-root", required=True, type=Path)

    p_hc = sub.add_parser("healthcheck", help="Post-update read-only health and ledger consistency check")
    p_hc.add_argument("--home", required=True, type=Path)
    p_hc.add_argument("--port", type=int, default=8770)

    p_upd = sub.add_parser("update", help="Controlled production update with auto-rollback (requires --confirm-deploy)")
    p_upd.add_argument("--package", required=True, type=Path)
    p_upd.add_argument("--home", required=True, type=Path)
    p_upd.add_argument("--install-dir", required=True, type=Path)
    p_upd.add_argument("--backup-root", required=True, type=Path)
    p_upd.add_argument("--port", type=int, default=8770)
    p_upd.add_argument("--allow-during-duty", action="store_true")
    p_upd.add_argument("--confirm-deploy", action="store_true")

    p_rb = sub.add_parser("rollback", help="Controlled binary rollback (preserves live DB by default; disaster DB restore requires independent auth)")
    p_rb.add_argument("--backup-dir", required=True, type=Path)
    p_rb.add_argument("--home", required=True, type=Path)
    p_rb.add_argument("--install-dir", required=True, type=Path)
    p_rb.add_argument("--port", type=int, default=8770)
    p_rb.add_argument("--restore-db", type=Path, help="Disaster-recovery ONLY: backup SQLite path (requires independent authorization)")
    p_rb.add_argument("--disaster-restore-auth", help="Independent disaster-recovery approval/incident token (>=8 chars)")
    p_rb.add_argument(
        "--acknowledge-irreversible-external-sends",
        action="store_true",
        help="Explicitly confirm manual reconciliation of irreversible external WeCom sends before disaster DB restore",
    )
    p_rb.add_argument("--confirm-rollback", action="store_true")

    sub.add_parser("rehearsal", help="Run full isolated update & rollback rehearsal in temp directory")

    args = parser.parse_args()

    if args.cmd == "preflight":
        res = preflight_check(args.home, args.install_dir, allow_during_duty=args.allow_during_duty)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ready"] else 2
    if args.cmd == "package":
        res = package_release(
            args.binary,
            args.out_dir,
            runtime_root=args.runtime_root,
            test_report=args.test_report,
            allow_unverified_dev=args.allow_unverified_dev,
            irreversible_schema=args.irreversible_schema,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "verify-package":
        res = verify_package(args.package)
        print(json.dumps({"verified": True, "version": res["version"], "display_version": res.get("display_version"), "files": res["file_count"]}, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "backup":
        res = create_backup(args.home, args.install_dir, args.backup_root)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "healthcheck":
        db_info = inspect_database(args.home / "autopilot.db")
        overview = None
        http_err = None
        try:
            overview = http_json(args.port, "/api/overview")
        except Exception as err:
            http_err = str(err)
        ok = (
            db_info["integrity"] == "ok"
            and not db_info["ledger_errors"]
            and isinstance(overview, dict)
            and bool(overview.get("service", {}).get("worker_alive"))
        )
        print(
            json.dumps(
                {
                    "healthy": ok,
                    "http_error": http_err,
                    "worker_alive": overview.get("service", {}).get("worker_alive") if isinstance(overview, dict) else False,
                    "heartbeat_age": overview.get("service", {}).get("heartbeat_age") if isinstance(overview, dict) else None,
                    "database": db_info,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if ok else 1
    if args.cmd == "update":
        mf = verify_package(args.package)
        if mf.get("dev_only") or mf.get("git_dirty"):
            raise RuntimeError("dev-only 或 dirty 工作区构建包禁止用于生产更新")
        pre = preflight_check(args.home, args.install_dir, allow_during_duty=args.allow_during_duty)
        if not pre["ready"]:
            print(json.dumps(pre, ensure_ascii=False, indent=2))
            return 2
        if not args.confirm_deploy:
            print(json.dumps({"dry_run": True, "message": "未传 --confirm-deploy，仅完成校验与预检，未改动生产实例", "preflight": pre}, ensure_ascii=False, indent=2))
            return 0

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        rollback_dir = args.install_dir.parent / f"{args.install_dir.name}.rollback-{stamp}"
        failed_dir = args.install_dir.parent / f"{args.install_dir.name}.failed-{stamp}"
        cfg_before = pre["config_sha256"]
        groups_before = pre["database"]["groups_hash"]
        old_exe = args.install_dir / mf["binary"]

        service_running = port_open(args.port)
        was_paused = False
        we_paused = False
        stopped = False
        moved = False
        try:
            if service_running:
                ov0 = http_json(args.port, "/api/overview", timeout=5.0)
                was_paused = bool(ov0.get("paused")) if isinstance(ov0, dict) else False
                if not was_paused:
                    we_paused = True
                    http_json(args.port, "/api/pause", {"paused": True}, timeout=5.0)
                    # Poll until service reflects paused=True and zero in-flight work remains.
                    pause_deadline = time.monotonic() + 30.0
                    paused_ok = False
                    while time.monotonic() < pause_deadline:
                        ov_p = http_json(args.port, "/api/overview", timeout=3.0)
                        if isinstance(ov_p, dict) and ov_p.get("paused") is True:
                            recheck = preflight_check(args.home, args.install_dir, allow_during_duty=True)
                            if recheck["ready"]:
                                paused_ok = True
                                break
                        time.sleep(0.5)
                    if not paused_ok:
                        raise RuntimeError("暂停等待超时或仍存在在途工单，放弃本次更新")

                stopped = True
                http_json(args.port, "/api/service/stop", {}, timeout=5.0)
                if not wait_for_port_closed(args.port, 20.0):
                    raise RuntimeError(f"旧服务停止超时，端口 {args.port} 仍被占用")
                if not wait_for_exe_unlocked(old_exe, 20.0):
                    raise RuntimeError(f"旧进程尚未完全退出（文件仍被锁定）: {old_exe}")

            # Re-verify completely quiescent DB & take clean online backup AFTER stop.
            quiescent = preflight_check(args.home, args.install_dir, allow_during_duty=True)
            if not quiescent["ready"]:
                raise RuntimeError(f"停机后静默复核未通过: {quiescent['blockers']}")
            bmeta = create_backup(args.home, args.install_dir, args.backup_root)

            args.install_dir.rename(rollback_dir)
            moved = True
            shutil.copytree(args.package, args.install_dir)
            exe = args.install_dir / mf["binary"]
            ver_info = verify_binary_version(exe, mf)

            _launch_service(exe, args.home, args.install_dir)
            ov = _wait_worker_healthy(args.port, timeout_s=25.0)
            post_db = inspect_database(args.home / "autopilot.db")
            cfg_after = sha256_file(args.home / "config.json") if (args.home / "config.json").is_file() else None
            if (
                not isinstance(ov, dict)
                or not ov.get("service", {}).get("worker_alive")
                or int(ov.get("service", {}).get("worker_restarts") or 0) > 0
                or post_db["integrity"] != "ok"
                or post_db["ledger_errors"]
                or cfg_after != cfg_before
                or post_db["groups_hash"] != groups_before
            ):
                raise RuntimeError("更新后健康检查失败，触发自动回滚")

            if we_paused:
                http_json(args.port, "/api/pause", {"paused": False}, timeout=5.0)
                ov_resumed = http_json(args.port, "/api/overview", timeout=3.0)
                if isinstance(ov_resumed, dict) and ov_resumed.get("paused") is True:
                    raise RuntimeError("更新后恢复取消暂停失败，触发自动回滚")

            print(
                json.dumps(
                    {
                        "updated": True,
                        "version": mf["version"],
                        "display_version": ver_info.get("display_version"),
                        "restored_unpaused": we_paused,
                        "backup": bmeta,
                        "rollback_dir": str(rollback_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        except Exception as err:
            if stopped or moved:
                try:
                    http_json(args.port, "/api/service/stop", {}, timeout=3.0)
                except Exception:
                    pass
                wait_for_port_closed(args.port, 15.0)
                wait_for_exe_unlocked(args.install_dir / mf["binary"], 15.0)
            if args.install_dir.exists() and moved:
                args.install_dir.rename(failed_dir)
            if rollback_dir.exists() and not args.install_dir.exists():
                rollback_dir.rename(args.install_dir)
            rollback_healthy = False
            restored_unpaused = False
            if stopped and (args.install_dir / mf["binary"]).is_file():
                _launch_service(args.install_dir / mf["binary"], args.home, args.install_dir)
                ov_rb = _wait_worker_healthy(args.port, timeout_s=20.0)
                rollback_healthy = bool(isinstance(ov_rb, dict) and ov_rb.get("service", {}).get("worker_alive"))
                if rollback_healthy and we_paused:
                    try:
                        http_json(args.port, "/api/pause", {"paused": False}, timeout=5.0)
                        restored_unpaused = True
                    except Exception:
                        pass
            elif we_paused and not stopped and port_open(args.port):
                try:
                    http_json(args.port, "/api/pause", {"paused": False}, timeout=5.0)
                    restored_unpaused = True
                    rollback_healthy = True
                except Exception:
                    pass
            print(
                json.dumps(
                    {
                        "updated": False,
                        "rolled_back": True,
                        "rollback_healthy": rollback_healthy,
                        "restored_unpaused": restored_unpaused,
                        "paused_for_safety": we_paused and not restored_unpaused,
                        "error": str(err),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1
    if args.cmd == "rollback":
        source_dir = resolve_backup_install_dir(args.backup_dir)
        cur_mf = (
            json.loads((args.install_dir / "release-manifest.json").read_text(encoding="utf-8"))
            if (args.install_dir / "release-manifest.json").is_file()
            else None
        )
        tgt_mf = (
            json.loads((source_dir / "release-manifest.json").read_text(encoding="utf-8"))
            if (source_dir / "release-manifest.json").is_file()
            else None
        )
        schema_incompatible = check_rollback_safety(cur_mf, tgt_mf, args.restore_db)
        db_guard = None
        if args.restore_db:
            db_guard = check_live_db_restore_guard(
                args.home / "autopilot.db",
                args.restore_db,
                disaster_restore_auth=args.disaster_restore_auth,
                acknowledge_irreversible_external_sends=args.acknowledge_irreversible_external_sends,
            )
        if not args.confirm_rollback:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "resolved_backup_install_dir": str(source_dir),
                        "schema_incompatible": schema_incompatible,
                        "database_policy": "disaster_restore_authorized" if args.restore_db else "preserved_live_db_default",
                        "db_restore_guard": db_guard,
                        "message": "回滚安全检查通过；正常回滚保留最新数据库仅回退兼容程序，传 --confirm-rollback 执行（需先停止运行中服务）",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if port_open(args.port):
            raise RuntimeError(f"检测到服务端口 {args.port} 仍在监听，禁止在服务运行期间执行回滚！请先停止服务后再回滚。")
        exe_name = (cur_mf or {}).get("binary") or "AnswerAutopilot.exe"
        if not wait_for_exe_unlocked(args.install_dir / exe_name, 10.0):
            raise RuntimeError(f"检测到程序文件仍被进程锁定，禁止覆盖回滚: {args.install_dir / exe_name}")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        if args.install_dir.exists():
            args.install_dir.rename(args.install_dir.parent / f"{args.install_dir.name}.pre-rollback-{stamp}")
        shutil.copytree(source_dir, args.install_dir)
        restore_info = None
        if args.restore_db:
            restore_info = safe_restore_database(
                args.home,
                args.restore_db,
                disaster_restore_auth=args.disaster_restore_auth,
                acknowledge_irreversible_external_sends=args.acknowledge_irreversible_external_sends,
            )
        print(
            json.dumps(
                {
                    "rolled_back": True,
                    "restored_from": str(source_dir),
                    "database_policy": "disaster_restore_executed" if args.restore_db else "preserved_live_db_default",
                    "restored_db": restore_info,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.cmd == "rehearsal":
        res = run_rehearsal()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
