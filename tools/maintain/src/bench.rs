use crate::common;
use anyhow::{Context, Result, ensure};
use chrono::{SecondsFormat, Utc};
use clap::{Parser, ValueEnum};
use serde_json::{Value, json};
use std::{collections::HashMap, fmt::Write, fs, path::PathBuf, process::Command, time::Instant};

#[derive(Clone, Copy, ValueEnum)]
enum Features {
    Default,
    NativeOcr,
}

#[derive(Parser)]
#[command(
    name = "aa-maintain bench",
    about = "Run and compare the offline Rust performance benchmarks"
)]
struct Args {
    #[arg(long, default_value_t = 20)]
    iterations: usize,
    #[arg(long, value_enum, default_value = "default")]
    features: Features,
    #[arg(long)]
    save_baseline: Option<PathBuf>,
    #[arg(long)]
    require_clean: bool,
    #[arg(long)]
    compare: Option<PathBuf>,
    #[arg(long, default_value_t = 25.)]
    max_p50_regression_pct: f64,
    #[arg(long, default_value_t = 50.)]
    max_regression_pct: f64,
    #[arg(long)]
    out_json: Option<PathBuf>,
    #[arg(long)]
    out_md: Option<PathBuf>,
}
fn n(v: &Value) -> f64 {
    v.as_f64().unwrap_or_default()
}
fn s(v: &Value) -> &str {
    v.as_str().unwrap_or_default()
}
fn delta(base: f64, now: f64, floor: f64) -> f64 {
    ((now - base) / base.max(floor) * 10_000.).round_ties_even() / 100.
}
pub fn compare(current: &Value, base: &Value, p95_limit: f64, p50_limit: f64) -> Result<Value> {
    let items = |v: &Value| {
        v["benchmarks"]
            .as_array()
            .is_some_and(|rows| !rows.is_empty())
    };
    ensure!(items(base) && items(current), "missing benchmark results");
    let index: HashMap<_, _> = base["benchmarks"]
        .as_array()
        .unwrap()
        .iter()
        .map(|r| (s(&r["name"]), r))
        .collect();
    let mut pending = index.clone();
    let mut rows = vec![];
    let mut bad = vec![];
    let mut slow = vec![];
    let mut warnings = vec![];
    for field in ["os", "rustc", "profile"] {
        let (a, b) = (&base["environment"][field], &current["environment"][field]);
        if !a.is_null() && !b.is_null() && a != b {
            warnings.push(format!(
                "environment.{field} differs: baseline={a} vs current={b}"
            ))
        }
    }
    if base["native_ocr"] != current["native_ocr"] {
        warnings.push("native_ocr feature differs".into())
    }
    if base["repo"]["git_dirty"] == true {
        warnings.push("baseline was recorded on a dirty working tree (git_dirty=true); re-record after commit for clean reference".into())
    }
    for c in current["benchmarks"].as_array().unwrap() {
        let name = s(&c["name"]);
        let Some(b) = pending.remove(name) else {
            ensure!(!index.contains_key(name), "duplicate benchmark {name}");
            rows.push(json!({"name":name,"status":"new","cur_p50_ms":c["p50_ms"],"cur_p95_ms":c["p95_ms"]}));
            continue;
        };
        let ok = c["output_checksum"] == b["output_checksum"];
        if !ok {
            bad.push(name)
        }
        let (a50, a95) = (n(&b["p50_ms"]), n(&b["p95_ms"]));
        let (c50, c95) = (n(&c["p50_ms"]), n(&c["p95_ms"]));
        let (d50, d95) = (delta(a50, c50, 0.2), delta(a95, c95, 1.));
        let mut status = "ok";
        for (label, base, cur, change, limit, floor) in [
            ("P50", a50, c50, d50, p50_limit, 0.2),
            ("P95", a95, c95, d95, p95_limit, 1.),
        ] {
            if change > limit && cur - base > floor {
                slow.push(format!("{name} ({label} +{change}%: {base}ms -> {cur}ms)"));
                status = "regressed";
            }
        }
        if !ok {
            status = "checksum_mismatch"
        }
        rows.push(json!({"name":name,"base_p50_ms":a50,"cur_p50_ms":c50,"p50_delta_pct":d50,"base_p95_ms":a95,"cur_p95_ms":c95,"p95_delta_pct":d95,
            "base_ops_per_sec":b["ops_per_sec"],"cur_ops_per_sec":c["ops_per_sec"],"checksum_match":ok,"status":status}));
    }
    let mut missing: Vec<_> = pending.into_keys().collect();
    missing.sort_unstable();
    ensure!(
        missing.is_empty(),
        "candidate omitted benchmarks: {}",
        missing.join(", ")
    );
    Ok(
        json!({"passed":bad.is_empty()&&slow.is_empty(),"max_p50_regression_pct":p50_limit,"max_p95_regression_pct":p95_limit,
        "environment_aligned":warnings.is_empty(),"environment_warnings":warnings,"baseline_git_sha":base["git_sha"],
        "current_git_sha":current["git_sha"],"checksum_mismatches":bad,"regressions":slow,"rows":rows}),
    )
}

fn markdown(v: &Value) -> Result<String> {
    let mut text = format!(
        "# Answer Autopilot 性能基准报告\n\n版本 {}，提交 {}，native-ocr {}。\n\n测量时间 {}。环境 {} / {}。总耗时 {} 秒。\n\n",
        s(&v["display_version"]),
        s(&v["git_sha"]),
        v["native_ocr"],
        s(&v["measured_at"]),
        s(&v["environment"]["os"]),
        s(&v["environment"]["rustc"]),
        v["wall_seconds"]
    );
    text.push_str("| 基准项 | 轮数 | P50 (ms) | P95 (ms) | 平均 (ms) | 每秒操作 | 输出校验和 |\n|---|---:|---:|---:|---:|---:|---|\n");
    for b in v["benchmarks"]
        .as_array()
        .context("missing benchmark results")?
    {
        writeln!(
            text,
            "| {} | {} | {:.3} | {:.3} | {:.3} | {:.2} | {} |",
            s(&b["name"]),
            b["iterations"],
            n(&b["p50_ms"]),
            n(&b["p95_ms"]),
            n(&b["mean_ms"]),
            n(&b["ops_per_sec"]),
            s(&b["output_checksum"])
        )?;
    }
    if !v["comparison"].is_null() {
        let c = &v["comparison"];
        writeln!(
            text,
            "\n## 前后对比结果\n\n{}。P50 和 P95 允许退化 {}% 和 {}%，底噪分别为 0.2 和 1.0 毫秒。环境一致性 {}。",
            if c["passed"] == true {
                "通过"
            } else {
                "失败"
            },
            c["max_p50_regression_pct"],
            c["max_p95_regression_pct"],
            c["environment_aligned"]
        )?;
        for w in c["environment_warnings"].as_array().into_iter().flatten() {
            writeln!(text, "\n{}", s(w))?
        }
        text.push_str("\n| 基准项 | 基线 P50 | 当前 P50 | P50 变化 (%) | 基线 P95 | 当前 P95 | P95 变化 (%) | 校验和一致 | 状态 |\n|---|---:|---:|---:|---:|---:|---:|---|---|\n");
        for r in c["rows"].as_array().into_iter().flatten() {
            writeln!(
                text,
                "| {} | {} | {} | {} | {} | {} | {} | {} | {} |",
                s(&r["name"]),
                r["base_p50_ms"],
                r["cur_p50_ms"],
                r["p50_delta_pct"],
                r["base_p95_ms"],
                r["cur_p95_ms"],
                r["p95_delta_pct"],
                r["checksum_match"],
                s(&r["status"])
            )?;
        }
    }
    Ok(text)
}

pub fn run(args: &[String]) -> Result<i32> {
    let args = Args::parse_from(std::iter::once("bench").chain(args.iter().map(String::as_str)));
    ensure!(args.iterations > 0, "--iterations must be positive");
    let repo = common::git_info()?;
    ensure!(
        !args.require_clean || repo["git_dirty"] == false,
        "--require-clean requires a clean checkout"
    );
    let native = matches!(args.features, Features::NativeOcr);
    let (env, offline) = common::build_rust_env(native)?;
    let mut cmd = Command::new(common::executable("cargo", &env));
    cmd.current_dir(common::root()).envs(&env).args([
        "run",
        "--manifest-path",
        "rust/Cargo.toml",
        "--release",
        "--locked",
        "--example",
        "perf_bench",
        "--quiet",
    ]);
    if offline {
        cmd.arg("--offline");
    }
    if native {
        cmd.args(["--features", "native-ocr"]);
    }
    let started = Instant::now();
    let out = cmd.arg("--").arg(args.iterations.to_string()).output()?;
    ensure!(
        out.status.success(),
        "perf_bench failed: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    let mut v: Value = serde_json::from_slice(&out.stdout)?;
    ensure!(
        !args.require_clean || v["git_dirty"] == false && common::git_info()?["git_dirty"] == false,
        "source changed during benchmark"
    );
    v["wall_seconds"] = json!((started.elapsed().as_secs_f64() * 1000.).round() / 1000.);
    v["measured_at"] = Utc::now().to_rfc3339_opts(SecondsFormat::Secs, true).into();
    v["repo"] = repo;
    v["environment"] = json!({"os":common::host_os(&env),"machine":std::env::consts::ARCH,"rustc":common::tool_version("rustc",&["--version"],&env),"profile":"release"});
    v["external_benchmarks_boundary"] = json!({"note":"真实 OCR、模型、企微和资源指标需单独采集。","items":["live_ocr_accuracy_and_latency","live_model_generation_latency_and_cost","live_wecom_send_and_readback_latency","idle_host_cpu_memory_footprint"]});
    if let Some(path) = args.compare {
        let base: Value = serde_json::from_slice(
            &fs::read(&path).with_context(|| format!("read baseline {}", path.display()))?,
        )?;
        v["comparison"] = compare(
            &v,
            &base,
            args.max_regression_pct,
            args.max_p50_regression_pct,
        )?;
    }
    for p in [args.save_baseline, args.out_json].into_iter().flatten() {
        common::write_json(&p, &v)?;
    }
    let md = markdown(&v)?;
    if let Some(p) = args.out_md {
        common::write_file(&p, &md)?
    } else {
        print!("{md}")
    }
    Ok(i32::from(v["comparison"]["passed"] == false))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn checksum_and_latency_have_independent_gates() {
        let b = json!({"benchmarks":[{"name":"queue","p50_ms":2.0,"p95_ms":8.0,"output_checksum":"a"}]});
        assert_eq!(compare(&b, &b, 50., 25.).unwrap()["passed"], true);
        let mut c = b.clone();
        c["benchmarks"][0]["output_checksum"] = "b".into();
        c["benchmarks"][0]["p95_ms"] = 14.0.into();
        let result = compare(&c, &b, 50., 25.).unwrap();
        assert_eq!(result["passed"], false);
        assert_eq!(result["checksum_mismatches"][0], "queue");
        assert_eq!(result["regressions"].as_array().unwrap().len(), 1);
        let mut incomplete = b.clone();
        incomplete["benchmarks"][0]["name"] = "different".into();
        assert!(compare(&incomplete, &b, 50., 25.).is_err());
    }
}
