//! Release operations. Mutations are gated by explicit deployment/rollback switches.
mod database;
mod package;
mod recovery;
mod rehearsal;
mod service;
use anyhow::{Context, Result};
use chrono::{Local, SecondsFormat, Utc};
use clap::{Args, Parser, Subcommand};
pub(crate) use database::inspect_database;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{BufReader, Read},
    path::{Path, PathBuf},
};

#[derive(Parser)]
#[command(
    name = "ops",
    about = "Answer Autopilot release, update and rollback operations"
)]
struct Cli {
    #[command(subcommand)]
    command: Action,
}

#[derive(Subcommand)]
enum Action {
    /// Read-only instance readiness check.
    Preflight {
        #[arg(long)]
        home: PathBuf,
        #[arg(long)]
        install_dir: Option<PathBuf>,
        #[arg(long)]
        allow_during_duty: bool,
    },
    /// Assemble a release with its SHA-256 manifest.
    Package(package::PackageArgs),
    VerifyPackage {
        #[arg(long)]
        package: PathBuf,
    },
    Backup {
        #[arg(long)]
        home: PathBuf,
        #[arg(long)]
        install_dir: PathBuf,
        #[arg(long)]
        backup_root: PathBuf,
    },
    Healthcheck {
        #[arg(long)]
        home: PathBuf,
        #[arg(long, default_value_t = 8770)]
        port: u16,
    },
    Update(service::Update),
    Rollback(recovery::Rollback),
    Rehearsal,
}
fn read_json(path: &Path) -> Result<Value> {
    let bytes = fs::read(path).with_context(|| format!("无法读取 {}", path.display()))?;
    serde_json::from_slice(bytes.strip_prefix(&[0xef, 0xbb, 0xbf]).unwrap_or(&bytes))
        .with_context(|| format!("JSON 无效: {}", path.display()))
}
fn write_json(path: &Path, v: &Value) -> Result<()> {
    fs::write(path, format!("{}\n", serde_json::to_string_pretty(v)?))?;
    Ok(())
}
fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
fn hash_file(path: &Path) -> Result<String> {
    let mut reader = BufReader::new(fs::File::open(path)?);
    let mut hash = Sha256::new();
    let mut buf = [0; 65536];
    loop {
        let n = reader.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hash.update(&buf[..n]);
    }
    Ok(format!("{:x}", hash.finalize()))
}
fn config_hash(home: &Path) -> Result<Option<String>> {
    let p = home.join("config.json");
    p.is_file().then(|| hash_file(&p)).transpose()
}
fn utc_now() -> String {
    Utc::now().to_rfc3339_opts(SecondsFormat::Secs, false)
}
fn stamp() -> String {
    Local::now().format("%Y%m%d-%H%M%S").to_string()
}
fn sibling(dir: &Path, tag: &str) -> Result<PathBuf> {
    let name = dir
        .file_name()
        .context("安装目录缺少目录名")?
        .to_string_lossy();
    Ok(dir.with_file_name(format!("{name}.{tag}-{}", stamp())))
}
fn truth(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}
fn array(v: &Value) -> &[Value] {
    v.as_array().map_or(&[], Vec::as_slice)
}
pub fn run(args: &[String]) -> Result<i32> {
    let cli =
        match Cli::try_parse_from(std::iter::once("ops").chain(args.iter().map(String::as_str))) {
            Ok(cli) => cli,
            Err(e) => {
                e.print()?;
                return Ok(e.exit_code());
            }
        };
    let (code, doc) = match cli.command {
        Action::Preflight {
            home,
            install_dir,
            allow_during_duty,
        } => {
            let v = database::preflight(&home, install_dir.as_deref(), allow_during_duty)?;
            (if v["ready"] == true { 0 } else { 2 }, v)
        }
        Action::Package(a) => (0, package::assemble(&a, &crate::common::git_info()?, true)?),
        Action::VerifyPackage { package: p } => {
            let m = package::verify(&p)?;
            (
                0,
                json!({"verified":true,"version":m["version"],"display_version":m["display_version"],"files":m["file_count"]}),
            )
        }
        Action::Backup {
            home,
            install_dir,
            backup_root,
        } => (0, package::backup(&home, &install_dir, &backup_root)?),
        Action::Healthcheck { home, port } => service::health(&home, port)?,
        Action::Update(a) => service::update(&a)?,
        Action::Rollback(a) => (0, recovery::rollback(&a)?),
        Action::Rehearsal => (0, rehearsal::exercise()?),
    };
    println!("{}", serde_json::to_string_pretty(&doc)?);
    Ok(code)
}
