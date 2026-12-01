use answer_autopilot::photo_catalog::assemble;
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value, json};
use std::io::{self, BufRead};
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let path = std::env::args_os().nth(1).ok_or("missing snapshot path")?;
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    for line in io::stdin().lock().lines() {
        let request: Value = serde_json::from_str(&line?)?;
        let catalog = assemble(
            &db,
            &request["row"],
            request["pictures"]
                .as_array()
                .ok_or("missing pictures")?
                .clone(),
            request["parts"].as_array().ok_or("missing parts")?,
            &request["makeup"],
        )?;
        println!(
            "{}",
            json!({"pictures":catalog.pictures,"context":catalog.context})
        );
    }
    Ok(())
}
