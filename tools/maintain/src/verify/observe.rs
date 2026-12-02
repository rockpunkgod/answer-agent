use super::{
    Capture, Runner, Source, Status, Step, command_status, elapsed, load_json, path_or_cwd,
};
use anyhow::{Context, Result};
use serde_json::Value;
use std::{
    path::Path,
    time::{Duration, Instant},
};

pub(super) fn run(runner: &mut Runner) -> bool {
    let Some(database) = runner.options.db.clone().filter(|path| path.is_file()) else {
        runner.push(
            Step::new(
                "l4_production_observation",
                Status::EnvLimited,
                0.0,
                0,
                "L4 需要可读取的 SQLite 数据库，请通过 --db 指定。",
            )
            .failure("missing or unreadable --db for L4"),
        );
        return false;
    };
    let source = runner.options.source_kind;
    let prefix = match source {
        Source::HistoricalSnapshot => "historical_snapshot",
        Source::LiveProduction => "l4_live",
    };

    let t = Instant::now();
    let name = format!("{prefix}_db_and_ledger_consistency");
    let (db_step, consistent) = match crate::ops::inspect_database(&database) {
        Ok(info) => {
            let consistent = info["integrity"] == "ok"
                && info["ledger_errors"].as_array().is_some_and(Vec::is_empty);
            let source_kind = source.label();
            let integrity = field(&info["integrity"]);
            let ledger = field(&info["ledger_entries"]);
            let open = info["active_tickets"].as_array().map_or(0, Vec::len);
            let details = format!(
                "source_kind={source_kind}, integrity={integrity}, ledger_entries={ledger}, open={open}"
            );
            let count = info["max_question_id"].as_u64().unwrap_or_default();
            let reason = format!(
                "DB/ledger integrity={integrity}, ledger_errors={}",
                info["ledger_errors"]
            );
            let step = Step::new(
                &name,
                command_status(consistent),
                elapsed(t),
                count,
                details,
            )
            .extra("database", info);
            (
                if consistent {
                    step
                } else {
                    step.failure(reason)
                },
                consistent,
            )
        }
        Err(err) => (
            Step::new(&name, Status::Failed, elapsed(t), 0, "").failure(err.to_string()),
            false,
        ),
    };
    runner.push(db_step);

    let t = Instant::now();
    let name = format!("{prefix}_business_metrics_check");
    let metric_step = match collect_metrics(runner, &database) {
        Ok(report) => {
            let source_kind = source.label();
            let metrics = &report["kpis"];
            let autonomous = field(&metrics["autonomous_completion"]["rate"]);
            let accuracy = field(&metrics["true_accuracy"]["status"]);
            let reliability = &metrics["continuous_fault_free_runtime"];
            let duty_basis = field(&reliability["duty_schedule_basis"]);
            let faults = field(&reliability["business_fault_count"]);
            let sample_count = report["scope"]["total_questions_in_scope"]
                .as_u64()
                .unwrap_or_default();
            let details = format!(
                "source_kind={source_kind}, autonomous={autonomous}, accuracy={accuracy}, duty_basis={duty_basis}, faults={faults}"
            );
            Step::new(name, Status::Passed, elapsed(t), sample_count, details)
                .extra("metrics", report)
        }
        Err(err) => Step::new(name, Status::Failed, elapsed(t), 0, "").failure(err.to_string()),
    };
    let metrics_ok = metric_step.status == Status::Passed;
    runner.push(metric_step);

    if source == Source::HistoricalSnapshot {
        runner.push(Step::new(
            "l4_live_rust_production_observation",
            Status::NotExecuted,
            0.0,
            0,
            "本次输入为历史快照。当前生产服务的只读健康探针未执行。",
        ));
        return false;
    }
    let t = Instant::now();
    let port = runner.options.port;
    let health_step = match live_worker_alive(port) {
        Ok(alive) => {
            let step = Step::new(
                "l4_live_service_health_probe",
                command_status(alive),
                elapsed(t),
                1,
                format!("port={port}, worker_alive={alive}"),
            );
            if alive {
                step
            } else {
                step.failure("live service worker_alive is false")
            }
        }
        Err(err) => Step::new(
            "l4_live_service_health_probe",
            Status::EnvLimited,
            elapsed(t),
            0,
            format!("无法完成本机生产服务的只读检查，端口 {port}。"),
        )
        .failure(format!("live workbench 127.0.0.1:{port}: {err}")),
    };
    let live = health_step.status == Status::Passed;
    runner.push(health_step);
    consistent && metrics_ok && live
}

fn collect_metrics(runner: &Runner, database: &Path) -> Result<Value> {
    let tmp = tempfile::tempdir().context("create isolated metrics output directory")?;
    let report = tmp.path().join("metrics.json");
    let database = path_or_cwd(database)?;
    let data_dir = match &runner.options.data_dir {
        Some(path) => path_or_cwd(path)?,
        None => database
            .parent()
            .context("database has no parent directory")?
            .to_path_buf(),
    };
    let mut command = runner.own_command("metrics")?;
    command
        .arg("--db")
        .arg(database)
        .arg("--data-dir")
        .arg(data_dir)
        .args([
            "--source-kind",
            runner.options.source_kind.label(),
            "--exclude-test-groups",
            "--out-json",
        ])
        .arg(&report);
    if let Some(reviews) = &runner.options.reviews {
        command.arg("--reviews").arg(path_or_cwd(reviews)?);
    }
    let result = Capture::read(&mut command).context("start read-only metrics")?;
    result.verify_success("read-only metrics")?;
    let document = load_json(&report)?;
    anyhow::ensure!(
        document["scope"]["total_questions_in_scope"].is_u64()
            && document["kpis"]["autonomous_completion"]
                .get("rate")
                .is_some()
            && document["kpis"]["true_accuracy"]["status"].is_string()
            && document["kpis"]["continuous_fault_free_runtime"]["duty_schedule_basis"].is_string()
            && document["kpis"]["continuous_fault_free_runtime"]["business_fault_count"].is_u64(),
        "read-only metrics output is missing required scope or KPI fields",
    );
    Ok(document)
}

fn live_worker_alive(port: u16) -> Result<bool> {
    let http = reqwest::blocking::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(3))
        .build()?;
    let response = http
        .get(format!("http://127.0.0.1:{port}/api/overview"))
        .send()?
        .error_for_status()?;
    let body: Value =
        serde_json::from_reader(response).context("invalid workbench overview JSON")?;
    Ok(body["service"]["worker_alive"].as_bool().unwrap_or(false))
}

fn field(value: &Value) -> String {
    value
        .as_str()
        .map(str::to_owned)
        .unwrap_or_else(|| value.to_string())
}
