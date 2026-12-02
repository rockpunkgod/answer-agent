mod bench;
mod common;
mod impact;
mod metrics;
mod ops;
mod verify;

use anyhow::{Result, bail};
use std::process::ExitCode;

fn dispatch() -> Result<i32> {
    let mut args = std::env::args().skip(1);
    let command = args.next().unwrap_or_else(|| "--help".into());
    let args: Vec<_> = args.collect();
    match command.as_str() {
        "bench" => bench::run(&args),
        "impact" => impact::run(&args),
        "metrics" => metrics::run(&args),
        "ops" => ops::run(&args),
        "verify" => verify::run(&args),
        "--help" | "-h" | "help" => {
            println!(
                "Answer Autopilot maintenance\n\nUsage: cargo aa <command> [options]\n\n  verify   Run a verification tier and write its reports\n  ops      Package, check, update or roll back an installation\n  bench    Measure and compare offline performance\n  metrics  Report business metrics from a read-only snapshot\n  impact   Analyze changed Rust modules\n\nUse <command> --help for details."
            );
            Ok(0)
        }
        _ => bail!("Unknown command {command:?}. Run cargo aa --help."),
    }
}

fn main() -> ExitCode {
    match dispatch() {
        Ok(code) => ExitCode::from(code as u8),
        Err(error) => {
            eprintln!("{error:#}");
            ExitCode::FAILURE
        }
    }
}
