//! A read-only receipt replay. All output receipts are written inside a temporary directory.
use answer_autopilot::usage::{Usage, describe, prompt_blocks};
use serde_json::{Value, json};
use std::error::Error;
use std::io::{self, BufWriter};

fn main() -> Result<(), Box<dyn Error>> {
    let input: Value = serde_json::from_reader(io::stdin().lock())?;
    let source = Usage::new(input["source"].as_str().ok_or("source required")?);
    let clock = input["clock"].as_f64().ok_or("clock required")?;
    let hours = input["hours"].as_f64().ok_or("hours required")?;
    let since = clock - hours * 3600.0;
    let seen = source.lines_at(since, clock);
    let summary = source.summary_at(hours, clock);

    let fingerprints: Vec<_> = input["prompts"]
        .as_array()
        .ok_or("prompts required")?
        .iter()
        .map(|messages| messages.as_array().and_then(|m| prompt_blocks(m)))
        .collect();
    let copy = tempfile::tempdir()?;
    let writer = Usage::new(copy.path());
    for call in input["calls"].as_array().ok_or("calls required")? {
        let now = call["at"].as_f64().ok_or("missing receipt time")?;
        let handle = match call["question_id"].as_i64() {
            Some(id) => writer.for_question(id),
            None => writer.clone(),
        };
        let purpose = call["purpose"].as_str().unwrap_or_default();
        let model = call["model"].as_str().unwrap_or_default();
        let messages = call["messages"]
            .as_array()
            .map(Vec::as_slice)
            .unwrap_or_default();
        if call["provider"] == "deepseek" {
            handle.deepseek_at(now, model, &call["response"], purpose, messages);
        } else {
            handle.record_at(
                now,
                call["provider"].as_str().ok_or("provider required")?,
                purpose,
                model,
                &Default::default(),
                None,
            );
        }
    }
    let mut months: Vec<_> = std::fs::read_dir(copy.path())?
        .map(|f| f.map(|e| e.file_name().to_string_lossy().into_owned()))
        .collect::<Result<_, _>>()?;
    months.sort();
    let labels = [
        describe(
            &summary,
            "deepseek",
            Some(&["classify", "batch_plan_review"]),
            &[],
            "",
        ),
        describe(
            &summary,
            "deepseek",
            None,
            &["classify", "batch_plan_review"],
            "",
        ),
        describe(&summary, "u2", None, &[], "调用"),
        describe(&summary, "youdao", None, &[], "去手写"),
    ];
    let result = json!({"read":seen, "summary":summary, "labels":labels, "fingerprints":fingerprints,
                       "written": writer.lines_at(since, clock), "files":months});
    serde_json::to_writer(BufWriter::new(io::stdout().lock()), &result)?;
    Ok(())
}
