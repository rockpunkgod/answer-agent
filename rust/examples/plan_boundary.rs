#[cfg(feature = "native-ocr")]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    use answer_autopilot::{
        config::Settings,
        model_prompts::PlanningOrder,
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
    let args = env::args_os()
        .skip(1)
        .map(PathBuf::from)
        .collect::<Vec<_>>();
    let [home, thumbs, bank, cloze, library, models] = args.as_slice() else {
        return Err("expected six resource paths".into());
    };
    let cfg = Settings::load(home);
    let db = Store::open(&home.join("autopilot.db"))?;
    let bank = serde_json::from_slice(&fs::read(bank)?)?;
    let cloze = serde_json::from_slice(&fs::read(cloze)?)?;
    let order = PlanningOrder::default();
    let mut ocr = PageOcr::open(library, models).map_err(|e| e.to_string())?;
    for line in io::stdin().lock().lines() {
        let req: Value = serde_json::from_str(&line?)?;
        let id = req["id"].as_i64().ok_or("missing ticket ID")?;
        let row = rows(db.connection(), "select * from questions where id=?", [id])?
            .pop()
            .ok_or("no such ticket")?;
        let q = question_payload(&db, &row, &cfg, thumbs, &mut ocr, &bank, &cloze)?;
        let mut physical = Vec::new();
        let mut planner = Planner {
            order: &order,
            verified: &bank,
            cloze: &cloze,
            ocr: &mut ocr,
        };
        let out = planner.classify(&q, |messages, timeout, purpose| {
            let i = physical.len();
            physical.push(json!([messages, timeout, purpose]));
            req["responses"]
                .get(i)
                .and_then(Value::as_str)
                .map(str::to_owned)
                .ok_or("captured at provider".into())
        });
        println!(
            "{}",
            json!({"calls":physical,"plan":out.as_ref().ok(),"error":out.err()})
        );
    }
    Ok(())
}
#[cfg(not(feature = "native-ocr"))]
fn main() {
    eprintln!("Requires native OCR");
    std::process::exit(2);
}
