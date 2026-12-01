use answer_autopilot::local_intent::{self, LocalModel, reading};
use serde_json::{Value, json};
use std::{
    cell::{Cell, RefCell},
    collections::BTreeSet,
    io::{self, BufRead},
    time::Duration,
};
struct Recording<'a> {
    model: &'a str,
    saved: &'a Value,
    calls: RefCell<Vec<Value>>,
    index: Cell<usize>,
}
impl LocalModel for Recording<'_> {
    fn model(&self) -> &str {
        self.model
    }
    fn chat(
        &self,
        body: &Value,
        _: Option<Duration>,
        _: Option<Duration>,
    ) -> Result<Value, String> {
        self.calls.borrow_mut().push(body.clone());
        let i = self.index.get();
        self.index.set(i + 1);
        self.saved.get(i).cloned().ok_or("request captured".into())
    }
}
fn main() -> Result<(), Box<dyn std::error::Error>> {
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let model = Recording {
            model: v["model"].as_str().ok_or("model required")?,
            saved: &v["responses"],
            calls: Default::default(),
            index: Cell::new(0),
        };
        let q = &v["q"];
        let value = match v["action"].as_str() {
            Some("ingest") => (|| {
                let mut q = q.clone();
                let pending: BTreeSet<u32> =
                    serde_json::from_value(v["pending"].clone()).map_err(|e| e.to_string())?;
                let reading = local_intent::reuse::read_for_intake(
                    &mut q,
                    &model,
                    &v["previous_reading"],
                    &pending,
                    v["asked"].as_str(),
                )?;
                q["reading"] = reading.clone();
                let intent = local_intent::classify(&q, &model, &v["previous"])?;
                Ok(json!({"reading":reading,"intent":intent}))
            })(),
            Some("classify") => local_intent::classify(q, &model, &v["previous"]),
            Some("read") => {
                let pending: BTreeSet<u32> = serde_json::from_value(v["pending"].clone())?;
                reading::read_request(q, &model, &v["previous"], &pending, v["asked"].as_str())
            }
            Some("settle") => Ok(json!(local_intent::settle(
                v["category"].as_u64().ok_or("category required")? as usize,
                &v["data"],
                q["history"].as_array().map_or(&[][..], Vec::as_slice)
            ))),
            Some("correction") => Ok(local_intent::corrected_choice_plan(q).unwrap_or(Value::Null)),
            _ => Err("unknown action".into()),
        };
        println!(
            "{}",
            match value {
                Ok(value) => json!({"calls":model.calls.into_inner(),"value":value}),
                Err(error) => json!({"calls":model.calls.into_inner(),"error":error}),
            }
        );
    }
    Ok(())
}
