use answer_vision::printed_choices::{bind_gap_options, split_gap_options};
use serde_json::{Value, json};
use std::io;
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let rows: Vec<Value> = serde_json::from_reader(io::stdin().lock())?;
    let output: Vec<_> = rows
        .iter()
        .map(|r| {
            let first = r["p"].as_str().unwrap_or("");
            let following = r["q"].as_str().unwrap_or("");
            json!([
                split_gap_options(first, following).unwrap_or_default(),
                bind_gap_options(&r["catalog"], &r["task"])
            ])
        })
        .collect();
    serde_json::to_writer(io::stdout().lock(), &output)?;
    Ok(())
}
