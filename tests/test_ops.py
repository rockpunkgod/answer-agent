import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import call, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
import impact  # noqa: E402
import ops  # noqa: E402

SCHEMA_SQL = (REPO_ROOT / "rust" / "src" / "schema.sql").read_text(encoding="utf-8")


class TestOpsAndImpact(unittest.TestCase):
    def test_update_resumes_live_service_without_stopping_when_work_arrives(self) -> None:
        args = ["ops.py", "update", "--package", "package", "--home", "home",
                "--install-dir", "installed", "--backup-root", "backup", "--confirm-deploy"]
        idle = {"ready": True, "config_sha256": "same", "database": {"groups_hash": "same"}}
        with (
            patch.object(sys, "argv", args),
            patch.object(ops, "verify_package", return_value={"binary": "AnswerAutopilot.exe"}),
            patch.object(ops, "preflight_check", side_effect=[idle, {"ready": False}]),
            patch.object(ops, "port_open", return_value=True),
            patch.object(ops, "http_json", side_effect=[{"paused": False}, {}, {"paused": True}, {}]) as api,
            patch.object(ops.time, "monotonic", side_effect=[0, 1, 31]),
            patch.object(ops.time, "sleep"),
            redirect_stdout(StringIO()) as out,
        ):
            self.assertEqual(ops.main(), 1)
            self.assertTrue(json.loads(out.getvalue())["restored_unpaused"])
        self.assertEqual(api.call_args_list, [
            call(8770, "/api/overview", timeout=5.0),
            call(8770, "/api/pause", {"paused": True}, timeout=5.0),
            call(8770, "/api/overview", timeout=3.0),
            call(8770, "/api/pause", {"paused": False}, timeout=5.0),
        ])

    def test_ops_isolated_rehearsal_passes(self) -> None:
        result = ops.run_rehearsal()
        self.assertTrue(result["rehearsal_passed"])
        self.assertIn("dirty_tree_refused_for_formal_package", result["checks"])
        self.assertIn("tampered_package_rejected", result["checks"])
        self.assertIn("irreversible_schema_rollback_guard_enforced", result["checks"])
        self.assertIn("deep_state_diff_blocks_same_id_or_ledger_mutation_until_disaster_auth", result["checks"])

    def test_package_blocks_failed_quality_gate_and_dirty_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "AnswerAutopilot.exe"
            fake_bin.write_bytes(b"bin")
            bad_gate = root / "bad-report.json"
            bad_gate.write_text(json.dumps({"tier": "L2", "passed": False, "automated_passed": False}), encoding="utf-8")
            clean_repo = {
                "version": "1.1.0",
                "git_sha": "abc123456789",
                "git_branch": "main",
                "git_dirty": False,
                "dirty_details": {"staged": [], "unstaged": [], "untracked": []},
            }
            dirty_repo = {
                "version": "1.1.0",
                "git_sha": "abc123456789",
                "git_branch": "main",
                "git_dirty": True,
                "dirty_details": {"staged": [], "unstaged": [], "untracked": ["untracked.tmp"]},
            }

            with self.assertRaises(RuntimeError):
                ops.package_release(
                    fake_bin,
                    root / "out1",
                    test_report=bad_gate,
                    repo_override=clean_repo,
                    verify_binary_identity=False,
                )

            good_gate = root / "good-report.json"
            good_gate.write_text(json.dumps({"tier": "L2", "passed": True, "automated_passed": True}), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                ops.package_release(
                    fake_bin,
                    root / "out2",
                    test_report=good_gate,
                    repo_override=dirty_repo,
                    verify_binary_identity=False,
                )

            dev_mf = ops.package_release(
                fake_bin,
                root / "out3",
                allow_unverified_dev=True,
                repo_override=dirty_repo,
                verify_binary_identity=False,
            )
            self.assertTrue(dev_mf["dev_only"])
            self.assertTrue(dev_mf["git_dirty"])
            self.assertIn("-dirty", dev_mf["display_version"])
            self.assertIn("-dirty", (root / "out3" / "BUILD.txt").read_text(encoding="utf-8"))

    def test_db_rollback_guard_detects_same_id_state_and_rolling_ledger_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            live = home / "autopilot.db"
            bak = root / "backup.db"
            with closing(sqlite3.connect(live)) as conn:
                conn.executescript(SCHEMA_SQL)
                conn.execute("INSERT INTO groups(name, enabled) VALUES('测试', 1)")
                conn.execute(
                    "INSERT INTO questions(id,group_name,student,status,ack_state,created_at,updated_at,sent_segments) VALUES(1,'测试','学生1','SENDING','DUE','2026-12-01T10:00:00+09:00',1000.0,1)"
                )
                conn.execute(
                    "INSERT INTO kv(key,value) VALUES('send_ledger:测试', ?)",
                    [
                        json.dumps(
                            [
                                {"id": 1, "question_id": 1, "index": 0, "kind": "answer", "text": "段1"},
                                {"id": 2, "question_id": 1, "index": 1, "kind": "answer", "text": "段2"},
                            ]
                        )
                    ],
                )
                conn.execute(
                    "INSERT INTO kv(key,value) VALUES('read_boundary:测试', ?)",
                    [json.dumps({"version": 4, "confirmed_edge": "edge-1"})],
                )
                conn.commit()
            ops.backup_sqlite(live, bak)

            # 1) Even when DBs are identical, DB restore is NOT routine: requires independent disaster auth.
            with self.assertRaises(RuntimeError):
                ops.check_live_db_restore_guard(live, bak)
            ok_same = ops.check_live_db_restore_guard(live, bak, disaster_restore_auth="INC-2026-001")
            self.assertTrue(ok_same["state_diff"]["identical"])

            # 2) Same max_question_id (1) & same ledger entry count (2), but ticket progressed to SENT + ledger rotated!
            with closing(sqlite3.connect(live)) as conn:
                conn.execute("UPDATE questions SET status='SENT', ack_state='SENT', ack_at=1100.0, sent_segments=2 WHERE id=1")
                conn.execute(
                    "UPDATE kv SET value=? WHERE key='send_ledger:测试'",
                    [
                        json.dumps(
                            [
                                {"id": 2, "question_id": 1, "index": 1, "kind": "answer", "text": "段2"},
                                {"id": 2, "question_id": 1, "index": 2, "kind": "answer", "text": "段3滚动覆盖"},
                            ]
                        )
                    ],
                )
                conn.execute(
                    "UPDATE kv SET value=? WHERE key='read_boundary:测试'",
                    [json.dumps({"version": 4, "confirmed_edge": "edge-2"})],
                )
                conn.commit()

            diff = ops.compare_db_states(live, bak)
            self.assertFalse(diff["identical"])
            self.assertTrue(diff["has_irreversible_external_sends"])
            self.assertTrue(any("状态推进" in c for c in diff["changes"]))
            self.assertTrue(any("发送账本" in c for c in diff["changes"]))
            self.assertTrue(any("read_boundary" in c for c in diff["changes"]))

            # Auth alone without acknowledging irreversible external sends MUST still refuse!
            with self.assertRaises(RuntimeError):
                ops.check_live_db_restore_guard(
                    live,
                    bak,
                    disaster_restore_auth="INC-2026-001",
                    acknowledge_irreversible_external_sends=False,
                )

            # Both independent disaster auth + irreversible send acknowledgement allows audited restore.
            restored = ops.safe_restore_database(
                home,
                bak,
                disaster_restore_auth="INC-2026-001",
                acknowledge_irreversible_external_sends=True,
            )
            self.assertTrue(Path(restored["audit_receipt"]).is_file())
            self.assertTrue(Path(restored["pre_rollback_backup"]).is_file())

    def test_impact_analyzer_classifies_high_risk_and_low_risk_changes(self) -> None:
        high = impact.analyze(["rust/src/cursor/delivery.rs"])
        self.assertEqual(high["risk_level"], "high")
        self.assertTrue(high["independent_agent_review_advised"])
        self.assertIn("cursor::delivery", high["high_risk_modules"])

        schema = impact.analyze(["rust/src/schema.sql"])
        self.assertEqual(schema["risk_level"], "high")
        self.assertEqual(schema["recommended_tier"], "L3")

        low = impact.analyze(["README.md"])
        self.assertEqual(low["risk_level"], "low")
        self.assertEqual(low["recommended_tier"], "L1")
        self.assertFalse(low["independent_agent_review_advised"])

    def test_privacy_gate_detects_phone_secret_and_forbidden_files(self) -> None:
        from _toolchain import privacy_scan

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clean.md").write_text("Synthetic doc with no secrets.\n", encoding="utf-8")
            ok = privacy_scan(root, check_git_files=False)
            self.assertTrue(ok["passed"])

            synthetic_phone = "199" + "12345678"
            synthetic_key = "sk-" + "abc1234567890abcdef"
            (root / "leak.txt").write_text(f"contact {synthetic_phone} and {synthetic_key}\n", encoding="utf-8")
            (root / "prod.db").write_bytes(b"sqlite")
            bad = privacy_scan(root, check_git_files=False)
            self.assertFalse(bad["passed"])
            kinds = {f["kind"] for f in bad["findings"]}
            self.assertIn("cn_mobile_number", kinds)
            self.assertIn("api_key", kinds)
            self.assertIn("forbidden_private_file", kinds)


if __name__ == "__main__":
    unittest.main()
