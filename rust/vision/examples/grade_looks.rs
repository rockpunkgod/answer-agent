use answer_vision::grading;
use serde_json::{Value, json};
use std::io;
fn main() -> Result<(), Box<dyn std::error::Error>> {
    let jobs: Vec<Value> = serde_json::from_reader(io::stdin().lock())?;
    let mut results = Vec::new();
    for job in jobs {
        let looks = job["looks"].as_array().unwrap();
        let pen = job["pen"].as_str().unwrap();
        let mut halves = Vec::new();
        for i in [0, 1] {
            halves.push(grading::combine(&looks[i], &looks[i + 2], pen));
        }
        let parsed: Vec<_> = job["raw"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| grading::parse(s.as_str().unwrap()).map_err(str::to_owned))
            .collect();
        let normalized: Vec<_> = parsed
            .iter()
            .map(|p| match p {
                Ok(v) => v.clone(),
                Err(e) => json!({"error":e}),
            })
            .collect();
        let plain: Vec<_> = looks[..2].iter().map(grading::plain_marks).collect();
        results.push(json!([halves, grading::merge(&halves), normalized, plain]));
    }
    serde_json::to_writer(io::stdout().lock(), &results)?;
    Ok(())
}
