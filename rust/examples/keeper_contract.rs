//! Replays reachability receipts on an isolated database without running, inspecting, or killing host processes.
use answer_autopilot::{
    config::Settings,
    service::keeper::{Actions, Dependency, Keeper},
    store::Store,
};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{env, fs, path::PathBuf, process::ExitCode};
struct Recorded {
    tick: Value,
    actions: Vec<String>,
    index: u32,
}
impl Actions for Recorded {
    fn check(&mut self, d: &Dependency) -> String {
        self.actions.push(format!("check {}", d.name));
        self.tick[d.name].as_str().unwrap().to_owned()
    }
    fn learn(&mut self, d: &Dependency, _: &Connection, _: f64) -> Result<(), String> {
        self.actions.push(format!("learn {}", d.name));
        Ok(())
    }
    fn terminate_hung(&mut self, d: &Dependency) -> Result<(), String> {
        self.actions.push(format!("terminate {}", d.name));
        Ok(())
    }
    fn launch(
        &mut self,
        d: &Dependency,
        _: &Settings,
        _: &Connection,
    ) -> Result<(String, u32), String> {
        self.actions.push(format!("launch {}", d.name));
        if self.tick["fail"] == d.name {
            return Err("RuntimeError: isolated launch failure".into());
        }
        self.index += 1;
        Ok((format!("shadow-{}-script", d.name), 10000 + self.index))
    }
}
fn run() -> Result<(), String> {
    let h = PathBuf::from(env::args_os().nth(1).ok_or("home")?);
    if !h.join("keeper-shadow-only").is_file() {
        return Err("temporary fixture required".into());
    }
    let v: Value =
        serde_json::from_slice(&fs::read(h.join("ticks.json")).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?;
    let db = Store::open(&h.join("autopilot.db")).map_err(|e| e.to_string())?;
    let s = Settings::load(&h);
    let mut k = Keeper::default();
    let mut a = Recorded {
        tick: Value::Null,
        actions: vec![],
        index: 0,
    };
    for row in v.as_array().unwrap() {
        a.tick = row.clone();
        k.tick(&s, db.connection(), row["at"].as_f64().unwrap(), &mut a)?;
    }
    fs::write(h.join("sequence.json"), json!(a.actions).to_string()).map_err(|e| e.to_string())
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
