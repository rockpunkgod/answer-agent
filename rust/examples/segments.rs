//! JSONL adapter for comparing the native formatter to the Python reference.
use answer_autopilot::segments::*;
use serde_json::{Value, json};
use std::io::{self, BufRead, Write};

fn compare(input: &Value) -> Result<Value, Box<dyn std::error::Error>> {
    let text = input["text"].as_str().unwrap_or_default();
    let prefix = input["prefix"].as_str().unwrap_or_default();
    let limit = input["limit"].as_i64().unwrap_or(1500);
    let blocks = writing_blocks(text);
    let (head, summary) = split_summary(text);
    let mut parts = Vec::new();
    if let Some(items) = input["unclear_parts"].as_array() {
        for item in items {
            parts.push(UnclearPart {
                material: item[0].as_str().ok_or("material")?.to_owned(),
                numbers: serde_json::from_value(item[1].clone())?,
                reasons: serde_json::from_value(item[2].clone())?,
                unit: item[3].as_str().ok_or("unit")?.to_owned(),
            });
        }
    }
    let mut rewrite = |sentence: &str| {
        input["replacements"]
            .get(sentence)
            .and_then(Value::as_str)
            .map(str::to_owned)
    };
    let rewritten = humanize(
        text,
        input["replacements"]
            .is_object()
            .then_some(&mut rewrite as &mut SentenceRewriter<'_>),
    );
    Ok(json!({
        "split_summary": [head, summary],
        "split_unclear": split_unclear(text),
        "unclear_request": unclear_request(input["template"].as_str().unwrap_or_default(), &parts)?,
        "without_retake_requests": without_retake_requests(text),
        "segments": segments(text, limit),
        "writing_blocks": blocks,
        "freeze_messages": freeze_messages(&blocks, prefix, limit).map_or_else(|e| json!({"error":e}), |v| json!(v)),
        "answer_messages": answer_messages(&input["row"], limit).map_or_else(|_| json!({"error":"json"}), |v| v),
        "machine_sentences": machine_sentences(text),
        "humanize": rewritten
    }))
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut out = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let input: Value = serde_json::from_str(&line?)?;
        serde_json::to_writer(&mut out, &compare(&input)?)?;
        out.write_all(b"\n")?;
        out.flush()?;
    }
    Ok(())
}
