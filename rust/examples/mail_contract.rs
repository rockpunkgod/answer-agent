//! Exercise real mail formatting and queue state with a receipt collector, without SMTP.
use answer_autopilot::{config::Settings, service::mail, store::Store};
use serde_json::{Value, json};
use std::{env, fs, path::PathBuf, process::ExitCode};
fn run() -> Result<(), String> {
    let input = PathBuf::from(env::args_os().nth(1).ok_or("need isolated fixture")?);
    let home = input.parent().ok_or("expected fixture directory")?;
    if !home.join("mail-shadow-only").is_file() {
        return Err("expected fixture marker".into());
    }
    let v: Value = serde_json::from_slice(&fs::read(&input).map_err(|e| e.to_string())?)
        .map_err(|e| e.to_string())?;
    let cfg = Settings::load(home);
    let mut store = Store::open(&home.join("autopilot.db")).map_err(|e| e.to_string())?;
    let mut batches = vec![];
    for b in v["batches"].as_array().unwrap() {
        batches.push(
            mail::compose(
                &cfg,
                store.connection(),
                b.as_array().unwrap(),
                "shadow-build",
            )
            .map_err(|e| e.message)?,
        );
    }
    let mut ticks = vec![];
    for step in v["steps"].as_array().unwrap() {
        let mut captures = vec![];
        let time = step[0].as_f64().unwrap();
        let count = mail::tick(
            &cfg,
            store.connection_mut(),
            time,
            &mut |_, subject, body| {
                captures.push((subject.to_owned(), body.to_owned()));
                if step[1] == "err" {
                    Err("isolated delivery failure".into())
                } else {
                    Ok(())
                }
            },
            "shadow-build",
        )
        .map_err(|e| e.message)?;
        let mut state = serde_json::Map::new();
        for k in ["event", "quiet", "error", "pending"] {
            state.insert(
                k.into(),
                store
                    .get(&format!("mail_notice:{k}"))
                    .map_err(|e| e.to_string())?
                    .unwrap_or_default(),
            );
        }
        ticks.push(json!({"count":count,"captures":captures,"state":state}));
    }
    fs::write(
        home.join("mail-results.json"),
        json!({"batches":batches,"ticks":ticks}).to_string(),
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
