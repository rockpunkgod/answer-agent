use answer_vision::{
    cache::OriginalMatcher,
    photos::{load, signature},
};
use chrono::{Local, TimeZone};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::error::Error;
use std::io;
use std::path::Path;

fn main() -> Result<(), Box<dyn Error + Send + Sync>> {
    let input: Value = serde_json::from_reader(io::stdin().lock())?;
    let mut pixels = Vec::new();
    for path in input["files"].as_array().unwrap() {
        let p = load(Path::new(path.as_str().unwrap()))?;
        let mut sig = Vec::new();
        for dims in [(24, 32), (80, 80)] {
            let raw: Vec<u8> = signature(&p, dims)
                .iter()
                .flat_map(|f| f.to_le_bytes())
                .collect();
            sig.push(format!("{:x}", Sha256::digest(&raw)));
        }
        pixels.push(json!([
            p.dimensions(),
            format!("{:x}", Sha256::digest(p.as_raw())),
            sig
        ]));
    }
    let now = Local
        .timestamp_opt(input["stamp"].as_i64().unwrap(), 0)
        .single()
        .unwrap();
    let matcher = OriginalMatcher::default();
    let mut decisions = Vec::new();
    for _ in 0..3 {
        let mut selected = Vec::new();
        for path in input["thumbs"].as_array().unwrap() {
            let thumb = load(Path::new(path.as_str().unwrap()))?;
            let selected_file =
                matcher.find_original(&thumb, Path::new(input["cache"].as_str().unwrap()), now, 72);
            selected
                .push(selected_file.map(|p| p.file_name().unwrap().to_string_lossy().into_owned()));
        }
        decisions.push(selected);
    }
    serde_json::to_writer(
        io::stdout().lock(),
        &json!({"pixels":pixels,"decisions":decisions}),
    )?;
    Ok(())
}
