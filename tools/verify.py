#!/usr/bin/env python3
"""Unified tiered verification runner (L1 / L2 / L3 / L4) and TEST_REPORT.md generator.

Tiers:
  L1: Fast verification (format on managed Rust, cargo check, clippy, unit tests, JS syntax, Python tool tests). 0 paid calls.
  L2: Business regression (L1 + 6-domain fault regression suites + fault catalog consistency check). 0 paid calls.
  L3: Release acceptance (L2 + release build + version identity check + perf benchmark + isolated update/rollback rehearsal).
      Explicitly distinguishes `ISOLATED_PASS_PENDING_LIVE_ACCEPTANCE` from full release acceptance when
      live WeCom test-group & paid-model checks are `not_executed`.
  L4: Production passive observation (strictly read-only DB/metrics/health verification; zero synthetic messages).
      Explicitly distinguishes `HISTORICAL_SNAPSHOT_CHECK_ONLY` from `LIVE_L4_PASS`.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
from _toolchain import RUST_MANIFEST, build_rust_env, git_info, privacy_scan, resolve_exe, tool_version  # noqa: E402
import bench  # noqa: E402
import metrics  # noqa: E402
import ops  # noqa: E402

MANAGED_RUST_FMT_FILES = [
    "rust/build.rs",
    "rust/examples/perf_bench.rs",
    "rust/tests/regression_reading.rs",
    "rust/tests/regression_tickets.rs",
    "rust/tests/regression_vision_text.rs",
    "rust/tests/regression_verification.rs",
    "rust/tests/regression_delivery.rs",
    "rust/tests/regression_infra.rs",
]

TEST_LINE_RE = re.compile(r"^test\s+(.+?)\s+\.\.\.\s+(ok|FAILED|ignored)\b", re.MULTILINE)
NODE_TAP_PASS_RE = re.compile(r"^\s*ok\s+\d+\s+-\s+(.+?)\s*$", re.MULTILINE)


def run_cmd(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path = REPO_ROOT) -> tuple[int, str, str, float]:
    t0 = time.perf_counter()
    resolved = [resolve_exe(cmd[0], env or os.environ), *cmd[1:]]
    proc = subprocess.run(
        resolved,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr, round(time.perf_counter() - t0, 3)


def cargo_base(subcmd: str, offline: bool, native_ocr: bool) -> list[str]:
    cmd = ["cargo", subcmd]
    if offline:
        cmd.append("--offline")
    cmd.extend(["--manifest-path", str(RUST_MANIFEST), "--locked"])
    if native_ocr:
        cmd.extend(["--features", "native-ocr"])
    return cmd


def step_result(
    name: str,
    status: str,
    duration_sec: float,
    *,
    samples: int = 0,
    details: str = "",
    failure_reason: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": name,
        "status": status,  # passed | failed | skipped | not_executed | env_limited
        "duration_seconds": duration_sec,
        "sample_count": samples,
        "details": details,
    }
    if failure_reason:
        out["failure_reason"] = failure_reason
    if extra:
        out.update(extra)
    return out


def verify_tier(
    tier: str,
    *,
    native_ocr: bool = False,
    baseline_path: Path | None = None,
    db_path: Path | None = None,
    data_dir: Path | None = None,
    reviews_path: Path | None = None,
    bench_iterations: int = 15,
    source_kind: str = "historical_snapshot",
    port: int = 8770,
) -> dict[str, Any]:
    env, offline = build_rust_env(native_ocr=native_ocr)
    repo = git_info()
    steps: list[dict[str, Any]] = []
    executed_tests: set[str] = set()
    t_all = time.perf_counter()
    live_production_verified = False

    if tier == "L4":
        if not db_path or not db_path.is_file():
            steps.append(
                step_result(
                    "l4_production_observation",
                    "env_limited",
                    0.0,
                    details="未指定只读数据库路径（--db），跳过被动观测。",
                    failure_reason="missing --db for L4",
                )
            )
        else:
            is_live_source = source_kind == "live_production"
            prefix = "l4_live" if is_live_source else "historical_snapshot"

            t0 = time.perf_counter()
            db_info = ops.inspect_database(db_path)
            db_ok = db_info["integrity"] == "ok" and not db_info["ledger_errors"]
            steps.append(
                step_result(
                    f"{prefix}_db_and_ledger_consistency",
                    "passed" if db_ok else "failed",
                    round(time.perf_counter() - t0, 3),
                    samples=db_info["max_question_id"],
                    details=f"source_kind={source_kind}, integrity={db_info['integrity']}, ledger_entries={db_info['ledger_entries']}, open={len(db_info['active_tickets'])}",
                    failure_reason=None if db_ok else f"DB/ledger issue: {db_info['ledger_errors']}",
                    extra={"database": db_info},
                )
            )

            t1 = time.perf_counter()
            rep = metrics.collect_metrics(
                db_path=db_path,
                data_dir=data_dir or db_path.parent,
                reviews_path=reviews_path,
                exclude_test_groups=True,
                source_kind=source_kind,
            )
            rel = rep["kpis"]["continuous_fault_free_runtime"]
            steps.append(
                step_result(
                    f"{prefix}_business_metrics_check",
                    "passed",
                    round(time.perf_counter() - t1, 3),
                    samples=rep["scope"]["total_questions_in_scope"],
                    details=(
                        f"source_kind={source_kind}, autonomous={rep['kpis']['autonomous_completion']['rate']}, "
                        f"accuracy={rep['kpis']['true_accuracy']['status']}, "
                        f"duty_basis={rel['duty_schedule_basis']}, faults={rel['business_fault_count']}"
                    ),
                    extra={"metrics": rep},
                )
            )

            if is_live_source:
                t2 = time.perf_counter()
                try:
                    ov = ops.http_json(port, "/api/overview", timeout=3.0)
                    alive = isinstance(ov, dict) and bool(ov.get("service", {}).get("worker_alive"))
                    live_production_verified = db_ok and alive
                    steps.append(
                        step_result(
                            "l4_live_service_health_probe",
                            "passed" if alive else "failed",
                            round(time.perf_counter() - t2, 3),
                            samples=1,
                            details=f"port={port}, worker_alive={alive}",
                            failure_reason=None if alive else "live service worker_alive is false",
                        )
                    )
                except Exception as err:
                    steps.append(
                        step_result(
                            "l4_live_service_health_probe",
                            "env_limited",
                            round(time.perf_counter() - t2, 3),
                            details=f"无法连接运行中的生产工作台 127.0.0.1:{port}（{err}），未完成真实生产 L4 验收。",
                        )
                    )
            else:
                steps.append(
                    step_result(
                        "l4_live_rust_production_observation",
                        "not_executed",
                        0.0,
                        details="当前输入为历史快照（--source-kind historical_snapshot），仅作工具演练与历史参考，严禁冒充当前 Rust 生产实例 L4 验收。",
                    )
                )
    else:
        # --- L1 Checks ---
        # 1. Rust formatting check on managed/new files
        existing_fmt_targets = [str(REPO_ROOT / p) for p in MANAGED_RUST_FMT_FILES if (REPO_ROOT / p).is_file()]
        rc, out, err, dur = run_cmd(
            ["rustfmt", "--edition", "2024", "--config", "newline_style=Unix", "--check", *existing_fmt_targets],
            env=env,
        )
        steps.append(
            step_result(
                "rustfmt_managed_files",
                "passed" if rc == 0 else "failed",
                dur,
                samples=len(existing_fmt_targets),
                details=f"checked {len(existing_fmt_targets)} managed Rust files (untouched legacy files not mass-reformatted)",
                failure_reason=None if rc == 0 else (out + err).strip()[:500],
            )
        )

        # 2. Cargo check
        rc, out, err, dur = run_cmd(cargo_base("check", offline, native_ocr) + ["--lib", "--bins", "--tests"], env=env)
        steps.append(
            step_result(
                "rust_cargo_check",
                "passed" if rc == 0 else "failed",
                dur,
                details=f"features={'native-ocr' if native_ocr else 'default'}",
                failure_reason=None if rc == 0 else err.strip()[-800:],
            )
        )

        # 3. Cargo clippy (static analysis)
        rc, out, err, dur = run_cmd(cargo_base("clippy", offline, native_ocr) + ["--lib", "--bins", "--tests", "--quiet"], env=env)
        warn_count = len(re.findall(r"^warning:", err, re.MULTILINE))
        steps.append(
            step_result(
                "rust_clippy_static_analysis",
                "passed" if rc == 0 else "failed",
                dur,
                details=f"compile_ok={rc == 0}, existing_warnings={warn_count}",
                failure_reason=None if rc == 0 else err.strip()[-800:],
                extra={"warning_count": warn_count},
            )
        )

        # 4. Rust unit tests (lib + bins)
        rc, out, err, dur = run_cmd(cargo_base("test", offline, native_ocr) + ["--lib", "--bins"], env=env)
        lib_matches = TEST_LINE_RE.findall(out)
        for name, st in lib_matches:
            if st == "ok":
                executed_tests.add(name)
        steps.append(
            step_result(
                "rust_unit_tests",
                "passed" if rc == 0 else "failed",
                dur,
                samples=len(lib_matches),
                details=f"{sum(1 for _, s in lib_matches if s == 'ok')}/{len(lib_matches)} passed",
                failure_reason=None if rc == 0 else (out.strip()[-800:] if "FAILED" in out else (out + err).strip()[-800:]),
            )
        )

        # 5. Workbench frontend JS syntax check
        rc, out, err, dur = run_cmd(
            ["node", "-e", "new Function(require('fs').readFileSync('helpdesk/autopilot/ui/app.js','utf8'))"],
            env=env,
        )
        steps.append(
            step_result(
                "frontend_js_syntax",
                "passed" if rc == 0 else "failed",
                dur,
                samples=1,
                details="helpdesk/autopilot/ui/app.js parsed cleanly",
                failure_reason=None if rc == 0 else err.strip()[:400],
            )
        )

        # 6. Browser extension worker JS tests (TAP reporter guarantees stable non-TTY parsing across Node 22/24 CI)
        rc, out, err, dur = run_cmd(
            ["node", "--experimental-vm-modules", "--test", "--test-reporter=tap", "tests/balance_worker.test.cjs"],
            env=env,
        )
        js_names = NODE_TAP_PASS_RE.findall(out)
        executed_tests.update(js_names)
        steps.append(
            step_result(
                "js_balance_worker_tests",
                "passed" if (rc == 0 and len(js_names) > 0) else "failed",
                dur,
                samples=len(js_names),
                details=f"{len(js_names)} tests passed (TAP)",
                failure_reason=None if (rc == 0 and len(js_names) > 0) else (out + err).strip()[-600:],
            )
        )

        # 7. Python engineering tooling unit tests (metrics, ops, impact)
        rc, out, err, dur = run_cmd(
            [sys.executable, "-X", "utf8", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"],
            env=env,
        )
        py_ran = re.search(r"Ran\s+(\d+)\s+test", err)
        py_count = int(py_ran.group(1)) if py_ran else 0
        steps.append(
            step_result(
                "python_engineering_tests",
                "passed" if rc == 0 else "failed",
                dur,
                samples=py_count,
                details=f"{py_count} tests passed (metrics, ops, impact)",
                failure_reason=None if rc == 0 else (out.strip()[-800:] if "FAILED" in out else (out + err).strip()[-800:]),
            )
        )

        # 8. Privacy & secret hygiene gate (reused by L1/L2/L3, CI, and ops.py package)
        t_priv = time.perf_counter()
        priv = privacy_scan(REPO_ROOT, check_git_files=True)
        steps.append(
            step_result(
                "privacy_and_secret_gate",
                "passed" if priv["passed"] else "failed",
                round(time.perf_counter() - t_priv, 3),
                samples=priv["scanned_files"],
                details=f"scanned={priv['scanned_files']}, findings={priv['finding_count']}, external={priv['external_scanner'] or 'builtin'}",
                failure_reason=None if priv["passed"] else json.dumps(priv["findings"][:10], ensure_ascii=False),
            )
        )

        # --- L2 Business Regression Checks ---
        if tier in ("L2", "L3"):
            # `--test '*'` runs ONLY integration/regression test targets under rust/tests/ (no double-counting lib unit tests).
            rc, out, err, dur = run_cmd(cargo_base("test", offline, native_ocr) + ["--test", "*"], env=env)
            reg_matches = TEST_LINE_RE.findall(out)
            for name, st in reg_matches:
                if st == "ok":
                    executed_tests.add(name)
            steps.append(
                step_result(
                    "rust_fault_regression_suites",
                    "passed" if rc == 0 else "failed",
                    dur,
                    samples=len(reg_matches),
                    details=f"{sum(1 for _, s in reg_matches if s == 'ok')}/{len(reg_matches)} integration & 6-domain regression tests passed",
                    failure_reason=None if rc == 0 else (out.strip()[-800:] if "FAILED" in out else (out + err).strip()[-800:]),
                )
            )

            # Validate fault_samples/catalog.json against executed tests
            t_cat = time.perf_counter()
            catalog = json.loads((REPO_ROOT / "tests" / "fault_samples" / "catalog.json").read_text(encoding="utf-8"))
            missing_cases: list[str] = []
            feature_skipped: list[str] = []
            evidence_gaps: list[str] = []
            covered_cases = 0
            for case in catalog.get("cases", []):
                cid = case["case_id"]
                if not case.get("reproducible_offline"):
                    evidence_gaps.append(cid)
                    continue
                req_feat = case.get("requires_feature")
                if req_feat == "native-ocr" and not native_ocr:
                    feature_skipped.append(cid)
                    continue
                tname = case.get("test_name")
                if tname and tname in executed_tests:
                    covered_cases += 1
                else:
                    missing_cases.append(f"{cid} ({tname})")
            steps.append(
                step_result(
                    "fault_sample_catalog_coverage",
                    "passed" if not missing_cases else "failed",
                    round(time.perf_counter() - t_cat, 3),
                    samples=covered_cases,
                    details=(
                        f"verified={covered_cases}, feature_skipped={len(feature_skipped)}, "
                        f"documented_evidence_gaps={len(evidence_gaps)}"
                    ),
                    failure_reason=None if not missing_cases else f"missing executed tests: {missing_cases}",
                    extra={
                        "feature_skipped_cases": feature_skipped,
                        "documented_evidence_gaps": evidence_gaps,
                    },
                )
            )

        # --- L3 Release Acceptance Checks ---
        if tier == "L3":
            # Release build + version identity check (verifies dirty marker consistency!)
            rc, out, err, dur = run_cmd(cargo_base("build", offline, native_ocr) + ["--release", "--bin", "answer-autopilot"], env=env)
            bin_path = Path(env["CARGO_TARGET_DIR"]) / "release" / ("answer-autopilot.exe" if os.name == "nt" else "answer-autopilot")
            ver_ok = False
            ver_payload: Any = None
            ver_err = None
            if rc == 0 and bin_path.is_file():
                v_rc, v_out, _, _ = run_cmd([str(bin_path), "version"], env=env)
                if v_rc == 0:
                    ver_payload = json.loads(v_out)
                    dirty_match = bool(ver_payload.get("git_dirty")) == bool(repo["git_dirty"])
                    disp = str(ver_payload.get("display_version") or "")
                    dirty_tag_ok = ("-dirty" in disp) if repo["git_dirty"] else ("-dirty" not in disp)
                    ver_ok = (
                        ver_payload.get("version") == repo["version"]
                        and ver_payload.get("git_sha") == repo["git_sha"]
                        and dirty_match
                        and dirty_tag_ok
                    )
                    if not ver_ok:
                        ver_err = f"version/dirty mismatch: binary={ver_payload} vs repo={repo}"
            steps.append(
                step_result(
                    "release_build_and_version_identity",
                    "passed" if (rc == 0 and ver_ok) else "failed",
                    dur,
                    samples=1,
                    details=(
                        f"display_version={ver_payload.get('display_version') if isinstance(ver_payload, dict) else 'error'}, "
                        f"dirty={ver_payload.get('git_dirty') if isinstance(ver_payload, dict) else 'error'}"
                    ),
                    failure_reason=None if (rc == 0 and ver_ok) else (ver_err or err.strip()[-600:] or "version mismatch"),
                    extra={"version_identity": ver_payload},
                )
            )

            # Performance benchmark & baseline compare
            t_b = time.perf_counter()
            try:
                b_rep = bench.run_benchmark(bench_iterations, native_ocr=native_ocr)
                b_cmp = None
                if baseline_path and baseline_path.is_file():
                    base_doc = json.loads(baseline_path.read_text(encoding="utf-8"))
                    b_cmp = bench.compare_reports(b_rep, base_doc, max_regression_pct=50.0, max_p50_regression_pct=25.0)
                    b_ok = b_cmp["passed"]
                    b_detail = f"{len(b_rep['benchmarks'])} benchmarks vs baseline ({'PASS' if b_ok else 'REGRESSED'})"
                    b_fail = None if b_ok else f"mismatches={b_cmp['checksum_mismatches']}, regressions={b_cmp['regressions']}"
                else:
                    b_ok = True
                    b_detail = f"{len(b_rep['benchmarks'])} benchmarks measured (no prior baseline compared)"
                    b_fail = None
                steps.append(
                    step_result(
                        "performance_benchmark_gate",
                        "passed" if b_ok else "failed",
                        round(time.perf_counter() - t_b, 3),
                        samples=len(b_rep["benchmarks"]),
                        details=b_detail,
                        failure_reason=b_fail,
                        extra={"benchmark_summary": b_rep["benchmarks"], "comparison": b_cmp},
                    )
                )
            except Exception as exc:
                steps.append(
                    step_result(
                        "performance_benchmark_gate",
                        "failed",
                        round(time.perf_counter() - t_b, 3),
                        failure_reason=str(exc),
                    )
                )

            # Isolated update/backup/rollback rehearsal
            t_r = time.perf_counter()
            try:
                reh = ops.run_rehearsal()
                steps.append(
                    step_result(
                        "isolated_update_and_rollback_rehearsal",
                        "passed" if reh["rehearsal_passed"] else "failed",
                        round(time.perf_counter() - t_r, 3),
                        samples=len(reh["checks"]),
                        details=", ".join(reh["checks"]),
                    )
                )
            except Exception as exc:
                steps.append(
                    step_result(
                        "isolated_update_and_rollback_rehearsal",
                        "failed",
                        round(time.perf_counter() - t_r, 3),
                        failure_reason=str(exc),
                    )
                )

            # Explicit non-executed authorization boundaries (NEVER faked or counted as full release acceptance)
            steps.append(
                step_result(
                    "live_wecom_test_group_verification",
                    "not_executed",
                    0.0,
                    details="实机企业微信「测试」群收发验证需人工在测试群触发并授权，不在此无头自动化中伪造。",
                )
            )
            steps.append(
                step_result(
                    "live_paid_model_evaluation",
                    "not_executed",
                    0.0,
                    details="真实付费模型（DeepSeek/U2/有道）在线质量与延迟验证默认关闭，避免未授权计费。",
                )
            )

    counts = {
        st: sum(1 for s in steps if s["status"] == st)
        for st in ("passed", "failed", "skipped", "not_executed", "env_limited")
    }
    automated_passed = counts["failed"] == 0 and counts["passed"] > 0
    full_release_accepted = (
        tier == "L3"
        and automated_passed
        and counts["not_executed"] == 0
        and counts["env_limited"] == 0
    )
    if not automated_passed:
        verdict = "FAIL"
    elif tier == "L4":
        verdict = "LIVE_L4_PASS" if live_production_verified else "HISTORICAL_SNAPSHOT_CHECK_ONLY"
    elif tier == "L3" and not full_release_accepted:
        verdict = "ISOLATED_PASS_PENDING_LIVE_ACCEPTANCE"
    else:
        verdict = "AUTOMATED_PASS"

    return {
        "schema_version": 2,
        "tier": tier,
        "verdict": verdict,
        "passed": automated_passed,
        "automated_passed": automated_passed,
        "full_release_accepted": full_release_accepted,
        "live_production_verified": live_production_verified,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "duration_seconds": round(time.perf_counter() - t_all, 3),
        "version": repo["version"],
        "display_version": repo["display_version"],
        "git_sha": repo["git_sha"],
        "git_branch": repo["git_branch"],
        "git_dirty": repo["git_dirty"],
        "native_ocr": native_ocr,
        "environment": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "rustc": tool_version(["rustc", "--version"], env),
            "cargo": tool_version(["cargo", "--version"], env),
            "clippy": tool_version(["cargo", "clippy", "--version"], env),
            "node": tool_version(["node", "--version"], env),
            "offline_registry": offline,
        },
        "summary": counts,
        "total_samples": sum(int(s.get("sample_count") or 0) for s in steps),
        "steps": steps,
    }


def render_test_report_md(report: dict[str, Any]) -> str:
    s = report["summary"]
    env = report["environment"]
    verdict_zh = {
        "AUTOMATED_PASS": "自动化验证通过（AUTOMATED_PASS）",
        "ISOLATED_PASS_PENDING_LIVE_ACCEPTANCE": "隔离自动化门禁通过，待补齐实机/授权项方可完整发布验收（ISOLATED_PASS_PENDING_LIVE_ACCEPTANCE）",
        "HISTORICAL_SNAPSHOT_CHECK_ONLY": "历史快照只读演练完成，非当前 Rust 生产验收（HISTORICAL_SNAPSHOT_CHECK_ONLY）",
        "LIVE_L4_PASS": "生产只读观测通过（LIVE_L4_PASS）",
        "FAIL": "验证失败（FAIL）",
    }.get(report["verdict"], report["verdict"])

    lines = [
        f"# Answer Autopilot 自动化验证报告（{report['tier']}）",
        "",
        "> 本报告由 `python tools/verify.py --write-report` 自动生成。禁止篡改结果，禁止将隔离自动化通过或历史快照检查冒充完整发布验收/真实生产 L4 验收。",
        "",
        "## 运行元数据",
        "",
        f"- **结论**：**{verdict_zh}**",
        f"- **验收状态拆解**：`automated_passed={report['automated_passed']}` | `full_release_accepted={report['full_release_accepted']}` | `live_production_verified={report['live_production_verified']}`",
        f"- **验证等级与特性**：`{report['tier']}`，`native_ocr={report['native_ocr']}`",
        f"- **版本与提交**：`{report['display_version']}`（branch: `{report['git_branch']}`, dirty: `{report['git_dirty']}`）",
        f"- **运行时间**：`{report['generated_at']}`（总耗时 `{report['duration_seconds']} s`，样本/用例总数 `{report['total_samples']}`）",
        f"- **运行环境**：`{env['os']}` | `{env['rustc']}` | `{env['clippy']}` | Node `{env['node']}` | Python `{env['python']}`",
        f"- **统计汇总**：通过 `{s['passed']}` | 失败 `{s['failed']}` | 跳过 `{s['skipped']}` | 未执行（需授权）`{s['not_executed']}` | 环境受限 `{s['env_limited']}`",
        "",
        "## 分项验证结果",
        "",
        "| 检查项 | 状态 | 样本/用例数 | 耗时 (s) | 说明 / 失败原因 |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    for st in report["steps"]:
        note = st.get("failure_reason") or st.get("details") or "-"
        note = note.replace("\n", " ").replace("|", "\\|")
        lines.append(
            f"| `{st['name']}` | `{st['status']}` | {st['sample_count']} | {st['duration_seconds']:.3f} | {note} |"
        )

    lines.extend(
        [
            "",
            "## 证据边界与未覆盖声明",
            "",
            "- 本报告中的自动化 Rust / JS / Python 回归与性能基准均在**隔离环境**执行，**真实付费模型调用数为 0**，**未向任何正式答疑群发送消息**。",
            "- 若 `full_release_accepted=false`，代表尚有 `not_executed`（测试群实机收发、受控付费模型抽检）或 `env_limited` 项未执行，**不得视作完整发布验收已闭环**。",
            "- 远程 GitHub Actions CI（`.github/workflows/ci.yml`）仅在实际推送到 GitHub 后才产生远程运行记录，本地执行结果不代替远程 CI 结果。",
            "- `tests/fault_samples/catalog.json` 中标为 `reproducible_offline: false` 的硬件/视觉缺口未在此计作通过，仍需在受控本地环境或「测试」群按 `docs/smoke-test-wechat.md` 验收。",
            "- 真实生产正确率、线上时延与云端账单由 `tools/metrics.py` 基于独立人工抽检与只读生产数据目录统计，历史快照检查不代替当前 Rust 生产版本 L4 验收。",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Answer Autopilot tiered verification runner")
    parser.add_argument("--tier", choices=["L1", "L2", "L3", "L4"], default="L1")
    parser.add_argument("--features", choices=["default", "native-ocr"], default="default")
    parser.add_argument("--baseline", type=Path, default=REPO_ROOT / "benchmarks" / "baseline.json")
    parser.add_argument("--bench-iterations", type=int, default=15)
    parser.add_argument("--db", type=Path, help="Read-only SQLite DB path for L4 observation")
    parser.add_argument("--data-dir", type=Path, help="Data dir for L4 observation")
    parser.add_argument("--reviews", type=Path, help="Optional independent review file for L4")
    parser.add_argument(
        "--source-kind",
        choices=["historical_snapshot", "live_production"],
        default="historical_snapshot",
        help="For L4: distinguish historical snapshot dry-runs from live production observation",
    )
    parser.add_argument("--port", type=int, default=8770, help="Live workbench port for L4 live_production probe")
    parser.add_argument("--out-json", type=Path, help="Output JSON report path")
    parser.add_argument("--write-report", action="store_true", help="Write TEST_REPORT.md in repository root")
    args = parser.parse_args()

    report = verify_tier(
        args.tier,
        native_ocr=(args.features == "native-ocr"),
        baseline_path=args.baseline,
        db_path=args.db,
        data_dir=args.data_dir,
        reviews_path=args.reviews,
        bench_iterations=args.bench_iterations,
        source_kind=args.source_kind,
        port=args.port,
    )

    out_json = args.out_json or (REPO_ROOT / "test-results" / f"verify-{args.tier}-latest.json")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    md = render_test_report_md(report)
    if args.write_report:
        (REPO_ROOT / "TEST_REPORT.md").write_text(md, encoding="utf-8", newline="\n")

    print(md)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for st in report["steps"]:
            if st["status"] == "failed":
                msg = (st.get("failure_reason") or st.get("details") or "failed").replace("\r", " ").replace("\n", " ")[:400]
                print(f"::error title={st['name']}::{msg}")
    return 0 if report["automated_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
