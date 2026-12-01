#!/usr/bin/env python3
"""Deterministic performance benchmark runner and before/after regression gate.

Builds and executes `rust/examples/perf_bench.rs` in release mode using fixed synthetic
fixtures, verifies deterministic output checksums across every iteration, checks
environment alignment, and compares P50/P95 latency and throughput against a saved baseline.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))
from _toolchain import RUST_MANIFEST, build_rust_env, git_info, resolve_exe, tool_version  # noqa: E402


def run_benchmark(iterations: int, *, native_ocr: bool = False) -> dict[str, Any]:
    env, offline = build_rust_env(native_ocr=native_ocr)
    cmd = [
        resolve_exe("cargo", env),
        "run",
        "--manifest-path",
        str(RUST_MANIFEST),
        "--release",
        "--locked",
        "--example",
        "perf_bench",
        "--quiet",
    ]
    if offline:
        cmd.insert(2, "--offline")
    if native_ocr:
        cmd.extend(["--features", "native-ocr"])
    cmd.extend(["--", str(iterations)])

    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed_sec = round(time.perf_counter() - t0, 3)
    if proc.returncode != 0:
        raise RuntimeError(f"perf_bench failed (exit {proc.returncode}):\n{proc.stderr}\n{proc.stdout}")

    payload = json.loads(proc.stdout)
    arch = platform.machine() or os.environ.get("PROCESSOR_ARCHITECTURE") or "unknown"
    payload["measured_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload["wall_seconds"] = elapsed_sec
    payload["environment"] = {
        "os": platform.platform(),
        "machine": arch,
        "rustc": tool_version(["rustc", "--version"], env),
        "profile": "release",
    }
    payload["repo"] = git_info()
    payload["external_benchmarks_boundary"] = {
        "note": "以下指标依赖外部服务/真实桌面硬件，由 tools/metrics.py 或受控本地实机另行采集，不在此离线基准中伪造：",
        "items": [
            "live_ocr_accuracy_and_latency (需本地 ONNX 权重与私有脱敏试卷集)",
            "live_model_generation_latency_and_cost (由 tools/metrics.py 从真实 usage-*.jsonl 统计)",
            "live_wecom_send_and_readback_latency (受控测试群 L3 实机)",
            "idle_host_cpu_memory_footprint (生产实例观测 L4)",
        ],
    }
    return payload


def compare_reports(
    current: dict[str, Any],
    baseline: dict[str, Any],
    max_regression_pct: float = 50.0,
    *,
    max_p50_regression_pct: float = 25.0,
) -> dict[str, Any]:
    base_map = {b["name"]: b for b in baseline.get("benchmarks", [])}
    rows: list[dict[str, Any]] = []
    checksum_mismatches: list[str] = []
    regressions: list[str] = []

    env_warnings: list[str] = []
    cur_env = current.get("environment") or {}
    base_env = baseline.get("environment") or {}
    for key in ("os", "rustc", "profile"):
        if base_env.get(key) and cur_env.get(key) and base_env.get(key) != cur_env.get(key):
            env_warnings.append(f"environment.{key} differs: baseline={base_env.get(key)!r} vs current={cur_env.get(key)!r}")
    if baseline.get("native_ocr") != current.get("native_ocr"):
        env_warnings.append(f"native_ocr feature differs: baseline={baseline.get('native_ocr')} vs current={current.get('native_ocr')}")
    if (baseline.get("repo") or {}).get("git_dirty"):
        env_warnings.append("baseline was recorded on a dirty working tree (git_dirty=true); re-record after commit for clean reference")

    for cur in current.get("benchmarks", []):
        name = cur["name"]
        base = base_map.get(name)
        if not base:
            rows.append({"name": name, "status": "new", "cur_p50_ms": cur["p50_ms"], "cur_p95_ms": cur["p95_ms"]})
            continue
        same_checksum = cur.get("output_checksum") == base.get("output_checksum")
        if not same_checksum:
            checksum_mismatches.append(name)

        base_p50 = float(base.get("p50_ms") or 0.0)
        cur_p50 = float(cur.get("p50_ms") or 0.0)
        p50_pct = round(((cur_p50 - base_p50) / max(base_p50, 0.2)) * 100.0, 2)
        p50_regressed = p50_pct > max_p50_regression_pct and (cur_p50 - base_p50) > 0.2

        base_p95 = float(base.get("p95_ms") or 0.0)
        cur_p95 = float(cur.get("p95_ms") or 0.0)
        # Apply a 1.0ms floor on P95 so Windows NTFS SQLite WAL tail jitter does not false-alarm.
        p95_pct = round(((cur_p95 - base_p95) / max(base_p95, 1.0)) * 100.0, 2)
        p95_regressed = p95_pct > max_regression_pct and (cur_p95 - base_p95) > 1.0

        regressed = p50_regressed or p95_regressed
        if p50_regressed:
            regressions.append(f"{name} (P50 +{p50_pct}%: {base_p50}ms -> {cur_p50}ms)")
        if p95_regressed:
            regressions.append(f"{name} (P95 +{p95_pct}%: {base_p95}ms -> {cur_p95}ms)")

        rows.append(
            {
                "name": name,
                "base_p50_ms": base_p50,
                "cur_p50_ms": cur_p50,
                "p50_delta_pct": p50_pct,
                "base_p95_ms": base_p95,
                "cur_p95_ms": cur_p95,
                "p95_delta_pct": p95_pct,
                "base_ops_per_sec": base.get("ops_per_sec"),
                "cur_ops_per_sec": cur.get("ops_per_sec"),
                "checksum_match": same_checksum,
                "status": "checksum_mismatch" if not same_checksum else ("regressed" if regressed else "ok"),
            }
        )

    return {
        "passed": not checksum_mismatches and not regressions,
        "max_p50_regression_pct": max_p50_regression_pct,
        "max_p95_regression_pct": max_regression_pct,
        "environment_aligned": len(env_warnings) == 0,
        "environment_warnings": env_warnings,
        "baseline_git_sha": baseline.get("git_sha"),
        "current_git_sha": current.get("git_sha"),
        "checksum_mismatches": checksum_mismatches,
        "regressions": regressions,
        "rows": rows,
    }


def render_markdown(report: dict[str, Any], comparison: dict[str, Any] | None = None) -> str:
    lines = [
        "# Answer Autopilot 性能基准报告",
        "",
        f"- 版本：`{report.get('display_version') or report.get('version')}` | Git SHA：`{report.get('git_sha')}` | `native_ocr`：`{report.get('native_ocr')}`",
        f"- 测量时间：`{report.get('measured_at')}` | 环境：`{report['environment']['os']}` ({report['environment']['machine']}) / `{report['environment']['rustc']}`",
        "",
        "| 基准项 | 迭代次数 | P50 (ms) | P95 (ms) | Mean (ms) | 吞吐 (ops/s) | 输出校验和 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for b in report.get("benchmarks", []):
        lines.append(
            f"| `{b['name']}` | {b['iterations']} | {b['p50_ms']:.3f} | {b['p95_ms']:.3f} | {b['mean_ms']:.3f} | {b['ops_per_sec']:.2f} | `{b['output_checksum']}` |"
        )
    if comparison:
        lines.extend(
            [
                "",
                "## 前后对比结果",
                "",
                f"- 对比结论：**{'PASS' if comparison['passed'] else 'FAIL'}**（阈值：P50 退化 ≤ {comparison['max_p50_regression_pct']}% [底噪 0.2ms]，P95 退化 ≤ {comparison['max_p95_regression_pct']}% [底噪 1.0ms]，输出校验和 100% 一致）",
                f"- 环境一致：`{comparison['environment_aligned']}`"
                + (f"（提示：{'; '.join(comparison['environment_warnings'])}）" if comparison["environment_warnings"] else ""),
                "",
                "| 基准项 | 基线 P50 (ms) | 当前 P50 (ms) | P50 变化 | 基线 P95 (ms) | 当前 P95 (ms) | P95 变化 | 校验和一致 | 状态 |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
            ]
        )
        for r in comparison["rows"]:
            if r["status"] == "new":
                lines.append(f"| `{r['name']}` | - | {r['cur_p50_ms']:.3f} | new | - | {r['cur_p95_ms']:.3f} | new | - | `new` |")
            else:
                lines.append(
                    f"| `{r['name']}` | {r['base_p50_ms']:.3f} | {r['cur_p50_ms']:.3f} | {r['p50_delta_pct']:+.2f}% | {r['base_p95_ms']:.3f} | {r['cur_p95_ms']:.3f} | {r['p95_delta_pct']:+.2f}% | `{r['checksum_match']}` | `{r['status']}` |"
                )
    lines.extend(["", "> 注：离线基准零付费 API 调用；真实模型/OCR/企微实机指标见 `tools/metrics.py` 与 L3/L4 观测。"])
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Answer Autopilot offline performance benchmarks")
    parser.add_argument("--iterations", type=int, default=20, help="Base iteration count (default: 20)")
    parser.add_argument("--features", choices=["default", "native-ocr"], default="default")
    parser.add_argument("--save-baseline", type=Path, help="Save measured results as baseline JSON (use a gitignored path such as benchmarks/baseline.json)")
    parser.add_argument("--require-clean", action="store_true", help="Refuse to run/archive baseline if git_dirty=true")
    parser.add_argument("--compare", type=Path, help="Compare against an existing baseline JSON")
    parser.add_argument("--max-p50-regression-pct", type=float, default=25.0, help="Max allowed P50 latency regression %%")
    parser.add_argument("--max-regression-pct", type=float, default=50.0, help="Max allowed P95 latency regression %%")
    parser.add_argument("--out-json", type=Path, help="Write full JSON report")
    parser.add_argument("--out-md", type=Path, help="Write Markdown summary")
    args = parser.parse_args()

    if args.require_clean and git_info().get("git_dirty"):
        raise SystemExit(
            "ERROR: 工作区存在未提交改动（git_dirty=true），--require-clean 要求仅在干净源码提交上生成或归档性能基线。"
        )

    report = run_benchmark(args.iterations, native_ocr=(args.features == "native-ocr"))
    if args.require_clean and (report.get("git_dirty") or (report.get("repo") or {}).get("git_dirty")):
        raise SystemExit(
            "ERROR: 编译期或仓库状态检测到脏工作区（git_dirty=true），拒绝按干净基线归档。"
        )
    comparison = None
    if args.compare and args.compare.is_file():
        baseline = json.loads(args.compare.read_text(encoding="utf-8"))
        comparison = compare_reports(
            report,
            baseline,
            max_regression_pct=args.max_regression_pct,
            max_p50_regression_pct=args.max_p50_regression_pct,
        )
        report["comparison"] = comparison

    if args.save_baseline:
        args.save_baseline.parent.mkdir(parents=True, exist_ok=True)
        args.save_baseline.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    md = render_markdown(report, comparison)
    if args.out_md:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(md, encoding="utf-8", newline="\n")
    else:
        print(md)

    if comparison and not comparison["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
