#[cfg(feature = "native-ocr")]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    use answer_autopilot::{
        config::Settings,
        question_payload::question_payload,
        store::{Store, rows},
    };
    use answer_vision::detector::PageOcr;
    use serde_json::Value;
    use std::{
        env, fs,
        io::{self, BufRead},
        path::PathBuf,
    };
    let args: Vec<PathBuf> = env::args_os().skip(1).map(PathBuf::from).collect();
    let [home, thumbs, bank, sheets, library, models] = args.as_slice() else {
        return Err("usage: worker_payload HOME THUMBS VERIFIED CLOZE ORT MODELS".into());
    };
    let settings = Settings::load(home);
    let store = Store::open(&home.join("autopilot.db"))?;
    let verified: Value = serde_json::from_slice(&fs::read(bank)?)?;
    let cloze: Value = serde_json::from_slice(&fs::read(sheets)?)?;
    let mut ocr = PageOcr::open(library, models).map_err(|e| e.to_string())?;
    for line in io::stdin().lock().lines() {
        let id = line?.parse::<i64>()?;
        let row = rows(
            store.connection(),
            "SELECT * FROM questions WHERE id=?",
            [id],
        )?
        .pop()
        .ok_or("ticket gone")?;
        let payload =
            question_payload(&store, &row, &settings, thumbs, &mut ocr, &verified, &cloze)?;
        println!("{}", payload);
    }
    Ok(())
}
#[cfg(not(feature = "native-ocr"))]
fn main() {
    eprintln!("worker_payload requires the native OCR build");
    std::process::exit(2)
}
