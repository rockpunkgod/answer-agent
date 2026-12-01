//! Archive real private snapshots into a new local-only git repository with recorded completions.
use answer_autopilot::{config::Settings, service::archive, store::Store};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    env, fs,
    path::{Path, PathBuf},
    process::ExitCode,
};
fn run() -> Result<(), String> {
    let h = PathBuf::from(env::args_os().nth(1).ok_or("temporary home required")?);
    if !h.join("archive-shadow-only").is_file() {
        return Err("fixture marker required".into());
    }
    let cfg = Settings::load(&h);
    let repo = h.join("archive");
    if Path::new(cfg.values["archive_repo_dir"].as_str().unwrap_or("")) != repo
        || cfg.values["archive_remote"] != ""
        || cfg.values["archive_push"] != false
    {
        return Err("archive fixture requires its own local repository and no remote".into());
    }
    let db = Store::open(&h.join("autopilot.db")).map_err(|e| e.to_string())?;
    let receipts: Value =
        serde_json::from_slice(&fs::read(h.join("receipts.json")).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?;
    let mut used = vec![];
    let mut model = |purpose: &str, q: i64, prompt: &str, input: &str| {
        let key = format!(
            "{:x}",
            Sha256::digest(format!("{purpose}\0{q}\0{prompt}\0{input}").as_bytes())
        );
        used.push(key.clone());
        receipts
            .get(&key)
            .cloned()
            .filter(|v| !v.is_null())
            .ok_or_else(|| "archived completion unavailable".into())
    };
    let result = archive::run_with_model(&cfg, db.connection(), true, &mut model)?;
    let again = archive::run_with_model(&cfg, db.connection(), true, &mut model)?;
    fs::write(
        h.join("verified.json"),
        json!({"result":result,"again":again,"used":used}).to_string(),
    )
    .map_err(|e| e.to_string())?;
    Ok(())
}
fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("{e}");
            ExitCode::FAILURE
        }
    }
}
