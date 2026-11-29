use answer_vision::checked_papers::{fingerprint, restore_option_labels, reviewed_ink};
use serde_json::{Value, json};
use std::{error::Error, fs::File, io, path::Path};
fn main() -> Result<(), Box<dyn Error>> {
    let bank: Value = serde_json::from_reader(File::open(
        std::env::args_os().nth(1).expect("verified_papers.json"),
    )?)?;
    let rows: Vec<Value> = serde_json::from_reader(io::stdin().lock())?;
    let mut output = Vec::new();
    for r in rows {
        let digest = fingerprint(Path::new(r["photo"]["image_path"].as_str().unwrap_or("")))
            .unwrap_or_default();
        let record = reviewed_ink(&bank, &digest, &r["grade"]);
        let text = restore_option_labels(&bank, &digest, r["photo"]["text"].as_str().unwrap_or(""));
        output.push(json!([record, text]));
    }
    serde_json::to_writer(io::stdout().lock(), &output)?;
    Ok(())
}
