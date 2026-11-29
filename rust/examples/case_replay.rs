//! Compare the archive format inside a caller-owned temporary directory using real captured PNG bytes.
use answer_autopilot::cursor::cases::{CaseRecorder, claim_shadow_report};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{
    fs,
    io::{self, BufRead, Write},
    path::Path,
};
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut out = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let data = Path::new(v["directory"].as_str().unwrap());
        if !data.join("test-owned").is_file() {
            return Err("private QA directory required".into());
        }
        let mut cases = CaseRecorder::with_limits(
            data,
            v["days"].as_u64().unwrap_or(14),
            v["limit"].as_u64().unwrap_or(256 * 1024 * 1024),
        )?;
        let response = match v["action"].as_str().unwrap() {
            "write" => {
                for f in v["frames"].as_array().unwrap() {
                    let bytes = f.as_str().map(fs::read).transpose()?;
                    cases.remember_page(bytes.as_deref())?;
                }
                json!(cases.record(
                    v["group"].as_str().unwrap(),
                    v["kind"].as_str().unwrap(),
                    &v["detail"]
                )?)
            }
            "prune" => json!(cases.prune(v["reserve"].as_u64().unwrap_or(0))?),
            "claim" => {
                let mut db = Connection::open(data.join("test.sqlite3"))?;
                db.execute(
                    "CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY,value TEXT)",
                    [],
                )?;
                json!(claim_shadow_report(
                    &mut db,
                    v["group"].as_str().unwrap(),
                    v["now"].as_f64().unwrap()
                )?)
            }
            _ => return Err("unsupported operation".into()),
        };
        serde_json::to_writer(&mut out, &response)?;
        writeln!(out)?;
        out.flush()?;
    }
    Ok(())
}
