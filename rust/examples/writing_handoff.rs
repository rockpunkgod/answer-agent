//! Replay classification and the resulting teacher conversation in one process, with only recorded model replies.
#[cfg(feature = "native-ocr")]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    use answer_autopilot::{
        brain::conversation::conversation,
        config::Settings,
        model_prompts::{AnswerPrompts, PlanningOrder},
        planning::classifier::Planner,
        question_payload::question_payload,
        store::{Store, rows},
    };
    use answer_vision::detector::PageOcr;
    use serde_json::{Value, json};
    use std::{
        env, fs,
        io::{self, BufRead},
        path::PathBuf,
    };
    let argv = env::args_os()
        .skip(1)
        .map(PathBuf::from)
        .collect::<Vec<_>>();
    let [home, thumbs, bundle, library, models] = argv.as_slice() else {
        return Err("private snapshot, thumbnails, bundle, runtime and models required".into());
    };
    if !home.join("writing-followup-shadow").is_file() {
        return Err("requires private shadow database".into());
    }
    let cfg = Settings::load(home);
    let db = Store::open(&home.join("autopilot.db"))?;
    let verified = serde_json::from_slice(&fs::read(bundle.join("verified_papers.json"))?)?;
    let cloze = serde_json::from_slice(&fs::read(bundle.join("cloze_transcripts.json"))?)?;
    let order = PlanningOrder::default();
    let mut prompts = AnswerPrompts::new(
        PathBuf::from(cfg.values["skill_root"].as_str().unwrap_or_default()),
        bundle.to_owned(),
    );
    let mut ocr = PageOcr::open(library, models).map_err(|e| e.to_string())?;
    for line in io::stdin().lock().lines() {
        let req: Value = serde_json::from_str(&line?)?;
        let id = req["id"].as_i64().ok_or("missing id")?;
        let row = rows(db.connection(), "select * from questions where id=?", [id])?
            .pop()
            .ok_or("ticket not found")?;
        let q = question_payload(&db, &row, &cfg, thumbs, &mut ocr, &verified, &cloze)?;
        let result = if req["source_grade"] == true {
            json!({"grading": q["grading"]})
        } else if req["responses"].is_array() {
            let mut calls = Vec::new();
            let mut planner = Planner {
                order: &order,
                verified: &verified,
                cloze: &cloze,
                ocr: &mut ocr,
            };
            let plan = planner.classify(&q, |messages, timeout, purpose| {
                let i = calls.len();
                calls.push(json!([messages, timeout, purpose]));
                req["responses"][i]
                    .as_str()
                    .map(str::to_owned)
                    .ok_or("no recorded reply".into())
            });
            json!({"calls":calls,"plan":plan.as_ref().ok(),"error":plan.err()})
        } else if req["resume"] == true {
            use answer_autopilot::answer_flow::{Review, prepare};
            let conn = db.connection();
            conn.execute_batch("SAVEPOINT check_saved_writing_plan")?;
            conn.execute("UPDATE questions SET status='ANSWERING' WHERE id=?", [id])?;
            let mut input = q.clone();
            let review = Review { cfg: &cfg, db: conn, row: &row, index: 1, total: 1 };
            let prepared = prepare::bind(&review, &mut input)?;
            let result = if let prepare::Plan::Tasks { tasks, .. } = prepared {
                let stored = rows(conn, "SELECT plan,context_plan FROM questions WHERE id=?", [id])?.pop().unwrap();
                let plans: Value = serde_json::from_str(stored["plan"].as_str().ok_or("missing saved plan")?)?;
                let context: Value = serde_json::from_str(stored["context_plan"].as_str().ok_or("missing saved scope")?)?;
                let mut t = tasks.into_iter().next().ok_or("no resumed task")?;
                let messages = conversation(&mut ocr, &cfg, &mut prompts, &input, &mut t, 1, 1)?;
                json!({"messages":messages,"plan":plans,"context":context})
            } else { return Err("existing request-only writing plan did not resume".into()); };
            conn.execute_batch("ROLLBACK TO check_saved_writing_plan; RELEASE check_saved_writing_plan")?;
            result
        } else {
            let mut task = req["task"].clone();
            let index = req["index"].as_u64().unwrap_or(1) as usize;
            let total = req["total"].as_u64().unwrap_or(1) as usize;
            let messages = conversation(&mut ocr, &cfg, &mut prompts, &q, &mut task, index, total)?;
            json!({"messages":messages})
        };
        println!("{}", result);
    }
    Ok(())
}
#[cfg(not(feature = "native-ocr"))]
fn main() {
    std::process::exit(2)
}
