use answer_autopilot::intake_text::*;
use serde_json::json;
use std::io::{self, BufRead};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    for line in io::stdin().lock().lines() {
        let text: String = serde_json::from_str(&line?)?;
        println!(
            "{}",
            json!([
                bare_ack(&text),
                question_numbers(&text)?,
                quoted_text(&text)?,
                settled_numbers(&text)?
            ])
        );
    }
    Ok(())
}
