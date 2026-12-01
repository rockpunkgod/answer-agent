import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
import metrics  # noqa: E402

SCHEMA_SQL = (REPO_ROOT / "rust" / "src" / "schema.sql").read_text(encoding="utf-8")


def create_synthetic_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_SQL)
    # Add extra columns matching rust/src/store.rs migrations.
    for stmt in [
        "ALTER TABLE events ADD COLUMN question_id INTEGER",
        "ALTER TABLE events ADD COLUMN group_name TEXT",
    ]:
        conn.execute(stmt)

    # 7 synthetic tickets covering all outcome classes:
    # #1 normal autonomous SENT within 60m SLA
    # #2 retried autonomous SENT within SLA (attempts=2)
    # #3 degraded autonomous SENT within SLA (search_degraded event)
    # #4 completed late SENT (> 60m)
    # #5 HUMAN takeover
    # #6 FAILED (ack_state=PENDING -> counts as ack SLA miss AND answer SLA miss)
    # #7 IGNORED (non-question)
    rows = [
        (1, "正式1群", "学生1", "SENT", "2026-11-30T19:10:00+09:00", 1796033400.0, "阅读理解", "SENT", 0, "2026-11-30T19:20:00+09:00", 1796033600.0, "讲解与汇总相符：21B"),
        (2, "正式1群", "学生2", "SENT", "2026-11-30T19:30:00+09:00", 1796034600.0, "完形填空", "SENT", 2, "2026-11-30T19:45:00+09:00", 1796034800.0, "讲解与汇总相符：1A"),
        (3, "正式1群", "学生3", "SENT", "2026-11-30T20:00:00+09:00", 1796036400.0, "语法填空", "SENT", 0, "2026-11-30T20:12:00+09:00", 1796036600.0, ""),
        (4, "正式1群", "学生4", "SENT", "2026-11-30T20:30:00+09:00", 1796038200.0, "应用文", "SENT", 0, "2026-11-30T22:00:00+09:00", 1796038400.0, ""),
        (5, "正式1群", "学生5", "HUMAN", "2026-11-30T21:00:00+09:00", 1796040000.0, "阅读理解", "SKIPPED", 0, None, None, ""),
        (6, "正式1群", "学生6", "FAILED", "2026-11-30T21:10:00+09:00", 1796040600.0, "七选五", "PENDING", 6, None, None, ""),
        (7, "正式1群", "学生7", "IGNORED", "2026-11-30T21:15:00+09:00", 1796040900.0, None, "PENDING", 0, None, None, ""),
    ]
    conn.executemany(
        """INSERT INTO questions(id,group_name,student,status,created_at,updated_at,kind,ack_state,attempts,sent_at,ack_at,check_note)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    conn.executemany(
        "INSERT INTO events(at,level,text,question_id,group_name) VALUES(?,?,?,?,?)",
        [
            ("2026-11-30T20:03:00+09:00", "WARN", "搜题结果不可信，继续作答", 3, "正式1群"),
            ("2026-11-30T20:40:00+09:00", "ERROR", "工作进程意外退出，准备重启", None, None),
            ("2026-11-30T20:40:15+09:00", "INFO", "工作进程已自动重启", None, None),
            ("2026-11-30T21:12:00+09:00", "ERROR", "题目 #6 已标记失败：网络超时", 6, "正式1群"),
            ("2026-11-30T22:00:00+09:00", "INFO", "正式1群：已把回答发给 学生4", 4, "正式1群"),
        ],
    )
    conn.commit()
    conn.close()


class TestMetricsEngine(unittest.TestCase):
    def test_four_kpis_and_strict_no_self_check_masquerade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "autopilot.db"
            create_synthetic_db(db)
            (root / "config.json").write_text(
                json.dumps(
                    {
                        "duty_hours": "19:00-08:00",
                        "weekend_duty_start": "11:00",
                        "duty_timezone": "Asia/Tokyo",
                        "ack_deadline_minutes": 15.0,
                        "answer_deadline_minutes": 60.0,
                    }
                ),
                encoding="utf-8",
            )
            # Synthetic usage with cloud DeepSeek + local Ollama + failed ticket #6 call
            usage_lines = [
                {"at": 1796033700.0, "question_id": 1, "provider": "deepseek", "purpose": "answer", "model": "deepseek-reasoner", "prompt": 2000, "hit": 1000, "miss": 1000, "output": 500, "reasoning": 200},
                {"at": 1796033710.0, "question_id": 1, "provider": "ollama", "purpose": "intent", "model": "qwen3.5:9b"},
                {"at": 1796040700.0, "question_id": 6, "provider": "deepseek", "purpose": "answer", "model": "deepseek-reasoner", "prompt": 1000, "hit": 0, "miss": 1000, "output": 100, "reasoning": 50},
            ]
            (root / "usage-2026-11.jsonl").write_text(
                "\n".join(json.dumps(x) for x in usage_lines) + "\n",
                encoding="utf-8",
            )

            # 1) Without independent reviews -> true_accuracy MUST remain unknown/None even though check_note is clean.
            rep = metrics.collect_metrics(
                db_path=db,
                data_dir=root,
                pricing_path=REPO_ROOT / "tools" / "pricing.example.json",
                source_kind="synthetic_test",
            )
            acc = rep["kpis"]["true_accuracy"]
            self.assertEqual(acc["status"], "unknown")
            self.assertIsNone(acc["rate"])
            self.assertEqual(acc["auxiliary_model_self_check"]["tickets_with_clean_check_note"], 2)
            self.assertIsNotNone(rep["scope"]["provenance_warning"])

            # 2) Autonomous completion: 3 within SLA (#1, #2, #3) out of 6 valid closed (#1..#6); #7 IGNORED excluded.
            aut = rep["kpis"]["autonomous_completion"]
            self.assertEqual(aut["valid_tickets_due"], 6)
            self.assertEqual(aut["autonomous_within_sla"], 3)
            self.assertAlmostEqual(aut["rate"], 0.5, places=4)
            self.assertEqual(aut["breakdown"]["normal_autonomous"], 1)
            self.assertEqual(aut["breakdown"]["retried_autonomous"], 1)
            self.assertEqual(aut["breakdown"]["degraded_autonomous"], 1)
            self.assertEqual(aut["breakdown"]["completed_late"], 1)
            self.assertEqual(aut["breakdown"]["human_takeover"], 1)
            self.assertEqual(aut["breakdown"]["abandoned_or_rejected"], 1)

            # 3) Cost separates local Ollama from cloud billing & tracks failed ticket spend.
            cost = rep["kpis"]["cost_per_ticket"]
            self.assertEqual(cost["billing_basis"], "estimated")
            self.assertEqual(cost["cloud_calls"], 2)
            self.assertEqual(cost["local_inference"]["calls"], 1)
            self.assertEqual(cost["failed_ticket_consumption"]["calls"], 1)
            self.assertGreater(cost["avg_direct_cost_per_completed_ticket"], 0)

            # 4) Reliability: 2 faults (1 system outage recovered in 15s + 1 terminal ticket #6 failure NOT recovered by unrelated #4 delivery!).
            rel = rep["kpis"]["continuous_fault_free_runtime"]
            self.assertEqual(rel["duty_schedule_basis"], "configured_shift")
            self.assertIsNone(rel["duty_schedule_warning"])
            self.assertEqual(rel["business_fault_count"], 2)
            self.assertEqual(rel["fault_breakdown"]["system_outage_faults"], 1)
            self.assertEqual(rel["fault_breakdown"]["ticket_terminal_failures"], 1)
            self.assertEqual(rel["auto_recovered_faults"], 1)
            self.assertAlmostEqual(rel["auto_recovery_success_rate"], 0.5, places=4)
            self.assertAlmostEqual(rel["mttr_seconds"], 15.0, places=2)
            # Ack SLA: #1..#4 SENT on time, #6 FAILED with PENDING ack -> 4/5 = 0.8 (not 4/4!).
            self.assertAlmostEqual(rel["ack_sla_rate"], 0.8, places=4)
            self.assertEqual(rel["ack_sla_counts"]["skipped_before_ack"], 1)
            # Answer SLA: #1..#3 on time, #4 late, #6 FAILED -> 3/5 = 0.6.
            self.assertAlmostEqual(rel["answer_sla_rate"], 0.6, places=4)
            self.assertEqual(rel["e2e_latency_seconds"]["count"], 4)
            self.assertIsNotNone(rel["e2e_latency_seconds"]["p95"])

            # 5) Audited missed tickets enter denominator cleanly, and unconfigured duty_hours emits explicit warning.
            empty_cfg = root / "empty-config.json"
            empty_cfg.write_text(json.dumps({"duty_hours": ""}), encoding="utf-8")
            rep_missed = metrics.collect_metrics(
                db_path=db,
                data_dir=root,
                config_path=empty_cfg,
                audited_missed=2,
                source_kind="historical_snapshot",
            )
            self.assertEqual(rep_missed["kpis"]["autonomous_completion"]["valid_tickets_due"], 8)
            self.assertEqual(rep_missed["kpis"]["autonomous_completion"]["missed_audit_status"], "audited_external_count_included")
            self.assertEqual(rep_missed["kpis"]["continuous_fault_free_runtime"]["duty_schedule_basis"], "unconfigured_24x7_fallback")
            self.assertIsNotNone(rep_missed["kpis"]["continuous_fault_free_runtime"]["duty_schedule_warning"])

            # 6) With independent reviews -> true_accuracy computes exact rate & sub-metrics.
            reviews_path = root / "reviews.jsonl"
            reviews_path.write_text(
                "\n".join(
                    [
                        json.dumps({"question_id": 1, "verdict": "correct", "original_match_ok": True, "ocr_ok": True, "final_answer_ok": True, "explanation_ok": True}),
                        json.dumps({"question_id": 2, "verdict": "incorrect", "original_match_ok": False, "ocr_ok": True, "final_answer_ok": False, "explanation_ok": False, "error_category": "wrong_option"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            rep2 = metrics.collect_metrics(
                db_path=db,
                data_dir=root,
                reviews_path=reviews_path,
                source_kind="synthetic_test",
            )
            self.assertEqual(rep2["kpis"]["true_accuracy"]["status"], "measured")
            self.assertAlmostEqual(rep2["kpis"]["true_accuracy"]["rate"], 0.5, places=4)
            self.assertEqual(rep2["kpis"]["true_accuracy"]["error_cause_distribution"]["wrong_option"], 1)

            # 7) Baseline comparison checks alignment and deltas (and detects misaligned config!).
            cmp_res = metrics.compare_baseline(rep2, rep)
            self.assertTrue(cmp_res["methodology_aligned"])
            self.assertEqual(cmp_res["deltas"]["autonomous_completion_rate"], 0.0)
            cmp_misaligned = metrics.compare_baseline(rep_missed, rep)
            self.assertFalse(cmp_misaligned["methodology_aligned"])


if __name__ == "__main__":
    unittest.main()
