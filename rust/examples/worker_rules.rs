use answer_autopilot::{choice_location, planning, segments, worker::writing};
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    error::Error,
    io::{self, BufRead},
};
fn s(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}
fn main() -> Result<(), Box<dyn Error>> {
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let q = &v["q"];
        let kind = s(&v["kind"]);
        let words = s(&v["words"]);
        let opt = v["writing"].as_bool();
        let wanted: BTreeSet<u32> = serde_json::from_value(v["wanted"].clone())?;
        let skip: BTreeSet<u32> = serde_json::from_value(v["skip"].clone())?;
        let images: Vec<i64> = serde_json::from_value(v["images"].clone())?;
        let tasks = planning::clean_tasks(&v["tasks"], kind, s(&v["targets"]), opt);
        let mut ensured = tasks.clone();
        planning::ensure_numbers(&mut ensured, &wanted, kind, &images)?;
        let mut summaries = vec![];
        for scoped in [false, true] {
            for grammar in [false, true] {
                for alternatives in [false, true] {
                    summaries.push(segments::summary_items(
                        s(&v["summary"]),
                        scoped,
                        grammar,
                        alternatives,
                    )?);
                }
            }
        }
        println!(
            "{}",
            json!({"summary_items":summaries,"choice":choice_location::decision(q)?,"words":writing::words(q),
            "writing":writing::writing_intent(q),"study":writing::material_study_request(q),"current_photos":writing::current_photos(q).iter().map(|p|&p["id"]).collect::<Vec<_>>(),
            "route":planning::route(kind,words,opt),"clean_tasks":tasks,"drop":planning::drop_numbers(&tasks,&skip)?,"ensure":ensured,
            "place":planning::place_numbers(&tasks,&wanted,&images)?,"missing":planning::context_missing(q,v["flagged"]==true)})
        );
    }
    Ok(())
}
