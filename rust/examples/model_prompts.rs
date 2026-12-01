use answer_autopilot::model_prompts::{AnswerPrompts, CLASSIFY, PlanningOrder};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::io::{self, BufRead};
use std::path::PathBuf;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args = std::env::args_os().skip(1).collect::<Vec<_>>();
    let [course, bundle] = args.as_slice() else {
        return Err("expected course and resources directories".into());
    };
    let mut prompts = AnswerPrompts::new(PathBuf::from(course), PathBuf::from(bundle));
    let order = PlanningOrder::default();
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let result = match v["mode"].as_str() {
            Some("classify") => json!(format!("{:x}", Sha256::digest(CLASSIFY.as_bytes()))),
            Some("answer") => {
                let text = prompts.answer_system(
                    v["kind"].as_str().ok_or("missing kind")?,
                    v["spec"].as_str().unwrap_or(""),
                )?;
                json!(format!("{:x}", Sha256::digest(text.as_bytes())))
            }
            Some("order") => {
                let batches = serde_json::from_value(v["batches"].clone())?;
                let blocks = order.order(
                    v["student"].as_str(),
                    v["id"].as_i64().ok_or("missing id")?,
                    batches,
                );
                json!(
                    blocks
                        .iter()
                        .map(|s| format!("{:x}", Sha256::digest(s.as_bytes())))
                        .collect::<Vec<_>>()
                )
            }
            _ => return Err("unknown mode".into()),
        };
        println!("{result}");
    }
    Ok(())
}
