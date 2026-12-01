//! Reference-comparison entry for the native settings reader and atomic writer.
use answer_autopilot::config::Settings;
use serde_json::{Value, json};
use std::{
    env,
    error::Error,
    io::{self, BufRead},
    path::PathBuf,
};

fn main() -> Result<(), Box<dyn Error>> {
    let home = PathBuf::from(
        env::args_os()
            .nth(1)
            .ok_or("expected isolated data directory")?,
    );
    let mut settings = Settings::load(&home);
    for line in io::stdin().lock().lines() {
        let action: Value = serde_json::from_str(&line?)?;
        let outcome = if let Some(changes) = action["changes"].as_object() {
            settings.save(changes)
        } else {
            settings = Settings::load(&home);
            Ok(())
        };
        let response = match outcome {
            Ok(()) => json!({"settings":settings.public()}),
            Err(error) => json!({"error":error}),
        };
        println!("{}", serde_json::to_string(&response)?);
    }
    Ok(())
}
