use super::{Capture, Runner, Status, Step, command_status, elapsed, load_json, path_or_cwd};
use anyhow::{Context, Result};
use serde_json::Value;
use std::{path::PathBuf, time::Instant};

pub(super) fn run(runner: &mut Runner, repo: &Value) {
    let t = Instant::now();
    let release = match release_identity(runner, repo) {
        Ok((identity, same)) => {
            let details = format!(
                "display_version={}, dirty={}",
                identity["display_version"], identity["git_dirty"]
            );
            let step = Step::new(
                "release_build_and_version_identity",
                command_status(same),
                elapsed(t),
                1,
                details,
            )
            .extra("version_identity", identity.clone());
            if same {
                step
            } else {
                step.failure(format!(
                    "version/dirty mismatch: binary={identity}, repository={repo}"
                ))
            }
        }
        Err(err) => Step::new(
            "release_build_and_version_identity",
            Status::Failed,
            elapsed(t),
            1,
            "",
        )
        .extra("version_identity", Value::Null)
        .failure(err.to_string()),
    };
    runner.push(release);

    let t = Instant::now();
    let bench = performance(runner, t).unwrap_or_else(|err| {
        Step::new(
            "performance_benchmark_gate",
            Status::Failed,
            elapsed(t),
            0,
            "",
        )
        .failure(err.to_string())
    });
    runner.push(bench);

    let t = Instant::now();
    let rehearsal = rehearsal(runner, t).unwrap_or_else(|err| {
        Step::new(
            "isolated_update_and_rollback_rehearsal",
            Status::Failed,
            elapsed(t),
            0,
            "",
        )
        .failure(err.to_string())
    });
    runner.push(rehearsal);

    runner.push(Step::new(
        "live_wecom_test_group_verification",
        Status::NotExecuted,
        0.0,
        0,
        "实机企业微信「测试」群收发验证需在测试群按授权单独执行。",
    ));
    runner.push(Step::new(
        "live_paid_model_evaluation",
        Status::NotExecuted,
        0.0,
        0,
        "真实付费模型的质量与延迟验证需单独授权。",
    ));
}

fn release_identity(runner: &Runner, repo: &Value) -> Result<(Value, bool)> {
    let build = Capture::read(runner.cargo("build", false).args([
        "--release",
        "--bin",
        "answer-autopilot",
        "--message-format=json-render-diagnostics",
    ]))
    .context("start release build")?;
    build.verify_success("release build")?;
    let exe = release_executable(&build.stdout)
        .context("release output has no answer-autopilot executable")?;
    let version = Capture::read(runner.command(&exe).arg("version"))
        .context("start built binary version check")?;
    version.verify_success("built binary version")?;
    let identity: Value =
        serde_json::from_str(&version.stdout).context("decode built binary identity")?;
    let same = identity_matches(&identity, repo);
    Ok((identity, same))
}

fn release_executable(stdout: &str) -> Option<PathBuf> {
    stdout
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .filter_map(|message| {
            if message["reason"] == "compiler-artifact"
                && message["target"]["name"] == "answer-autopilot"
            {
                return message["executable"].as_str().map(PathBuf::from);
            }
            None
        })
        .next_back()
}

fn identity_matches(binary: &Value, repo: &Value) -> bool {
    let Some(dirty) = repo["git_dirty"].as_bool() else {
        return false;
    };
    let Some(display) = binary["display_version"].as_str() else {
        return false;
    };
    !display.is_empty()
        && display.contains("-dirty") == dirty
        && binary["git_dirty"].as_bool() == Some(dirty)
        && repo["version"].is_string()
        && repo["git_sha"].is_string()
        && binary["version"] == repo["version"]
        && binary["git_sha"] == repo["git_sha"]
}

fn performance(runner: &Runner, t: Instant) -> Result<Step> {
    let out_dir = tempfile::tempdir().context("create isolated benchmark output directory")?;
    let out_file = out_dir.path().join("bench.json");
    let mut command = runner.own_command("bench")?;
    command
        .arg("--iterations")
        .arg(runner.options.bench_iterations.to_string())
        .args(["--features", runner.options.features.label(), "--out-json"])
        .arg(&out_file);
    let baseline = runner
        .options
        .baseline
        .clone()
        .unwrap_or_else(|| runner.root.join("benchmarks/baseline.json"));
    let comparing = baseline.is_file();
    anyhow::ensure!(
        comparing || runner.options.baseline.is_none(),
        "requested performance baseline does not exist at {}",
        baseline.display()
    );
    if comparing {
        command.arg("--compare").arg(path_or_cwd(&baseline)?).args([
            "--max-regression-pct",
            "50",
            "--max-p50-regression-pct",
            "25",
        ]);
    }
    let result = Capture::read(&mut command).context("start performance benchmark")?;
    if !out_file.is_file() {
        result.verify_success("performance benchmark")?;
    }
    let report = load_json(&out_file).context("read performance benchmark result")?;
    let count = report["benchmarks"]
        .as_array()
        .context("benchmark result has no measurements")?
        .len();
    anyhow::ensure!(count > 0, "benchmark result has no measurements");
    let comparison = report["comparison"].clone();
    let passed =
        result.code.success() && (!comparing || comparison["passed"].as_bool() == Some(true));
    let details = if comparing {
        format!(
            "{count} benchmarks vs baseline ({})",
            if passed { "PASS" } else { "REGRESSED" }
        )
    } else {
        format!("{count} benchmarks measured (baseline comparison unavailable)")
    };
    let step = Step::new(
        "performance_benchmark_gate",
        command_status(passed),
        elapsed(t),
        count as u64,
        details,
    )
    .extra("benchmark_summary", report["benchmarks"].clone())
    .extra("comparison", comparison.clone());
    Ok(if passed {
        step
    } else if comparison["passed"].as_bool() == Some(false) {
        step.failure(format!(
            "mismatches={}, regressions={}",
            comparison["checksum_mismatches"], comparison["regressions"]
        ))
    } else if comparing && comparison["passed"].as_bool().is_none() {
        step.failure("requested benchmark baseline comparison produced no outcome")
    } else {
        step.failure(result.summary(800))
    })
}

fn rehearsal(runner: &Runner, t: Instant) -> Result<Step> {
    let result = Capture::read(runner.own_command("ops")?.arg("rehearsal"))
        .context("start isolated operation rehearsal")?;
    let rehearsal: Value = serde_json::from_str(&result.stdout)
        .with_context(|| format!("parse isolated rehearsal result: {}", result.summary(800)))?;
    let checks: Vec<_> = rehearsal["checks"]
        .as_array()
        .context("isolated rehearsal did not report its checks")?
        .iter()
        .map(|check| {
            check
                .as_str()
                .map(str::to_owned)
                .unwrap_or_else(|| check.to_string())
        })
        .collect();
    let passed = result.code.success()
        && rehearsal["rehearsal_passed"].as_bool() == Some(true)
        && !checks.is_empty();
    let step = Step::new(
        "isolated_update_and_rollback_rehearsal",
        command_status(passed),
        elapsed(t),
        checks.len() as u64,
        checks.join(", "),
    );
    Ok(if passed {
        step
    } else {
        step.failure(format!(
            "isolated rehearsal failed: {}",
            rehearsal["errors"]
        ))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn cargo_build_artifact_selects_executable_for_explicit_target() {
        let stdout = concat!(
            "{\"reason\":\"compiler-artifact\",\"target\":{\"name\":\"dependency\"},\"executable\":null}\n",
            "{\"reason\":\"compiler-artifact\",\"target\":{\"name\":\"answer-autopilot\"},\"executable\":\"target/triple/release/answer-autopilot\"}\n",
            "{\"reason\":\"build-finished\",\"success\":true}\n"
        );
        assert_eq!(
            release_executable(stdout),
            Some(PathBuf::from("target/triple/release/answer-autopilot"))
        );
    }

    #[test]
    fn release_version_requires_matching_dirty_marker_and_sha() {
        let repo = json!({"version":"1.2.3","git_sha":"abc","git_dirty":true});
        let mut executable = json!({"version":"1.2.3","git_sha":"abc","git_dirty":true,"display_version":"1.2.3+abc-dirty"});
        assert!(identity_matches(&executable, &repo));
        executable["display_version"] = json!("1.2.3+abc");
        assert!(!identity_matches(&executable, &repo));
        executable["display_version"] = json!("1.2.3+abc-dirty");
        executable["git_sha"] = json!("def");
        assert!(!identity_matches(&executable, &repo));
    }
}
