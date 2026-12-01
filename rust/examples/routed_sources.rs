//! Shadow the mixed-version worker's source search on a private snapshot using saved receipts.
#[cfg(all(windows, feature = "native-ocr"))]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    use answer_autopilot::{
        config::Settings,
        group_routing,
        question_payload::question_payload,
        service,
        store::{Store, rows},
        worker::search_native::enrich,
    };
    use answer_vision::detector::PageOcr;
    use serde_json::{Value, json};
    use std::{env, fs, path::PathBuf};
    let mut args = env::args_os().skip(1);
    let home = PathBuf::from(args.next().ok_or("missing shadow home")?);
    let thumbs = PathBuf::from(args.next().ok_or("missing thumbnails")?);
    let exe = PathBuf::from(args.next().ok_or("missing packaged binary")?);
    if !home.join("routed-source-shadow").is_file() {
        return Err("需要独立回放库".into());
    }
    let cfg = Settings::load(&home);
    let store = Store::open(&home.join("autopilot.db"))?;
    let bundle = service::bundle_dir(&exe);
    let (rt, models) = service::ocr_files(&exe);
    let mut ocr = PageOcr::open(&rt, &models).map_err(|e| e.to_string())?;
    let bank = bundle.join("verified_papers.json");
    let verified = serde_json::from_slice(&fs::read(&bank)?)?;
    let cloze = serde_json::from_slice(&fs::read(bundle.join("cloze_transcripts.json"))?)?;
    for value in args {
        let id = value.to_string_lossy().parse::<i64>()?;
        let row = rows(
            store.connection(),
            "SELECT * FROM questions WHERE id=?",
            [id],
        )?
        .pop()
        .ok_or("找不到工单")?;
        group_routing::require_ticket(
            store.connection(),
            &cfg,
            row["group_name"].as_str().ok_or("缺少群名")?,
            id,
        )?;
        let plan: Vec<Value> = serde_json::from_str(row["plan"].as_str().unwrap_or("[]"))?;
        let mut q = question_payload(&store, &row, &cfg, &thumbs, &mut ocr, &verified, &cloze)?;
        let result = enrich::collect_sources(
            &mut ocr,
            &cfg,
            &mut q,
            &plan,
            &bank,
            store.connection(),
            true,
        )?;
        let cloze: Vec<_> = plan
            .iter()
            .filter(|t| t["type"] == "完形填空")
            .map(|t| answer_autopilot::brain::marking::blank_map(&q, t, "完形填空"))
            .collect();
        println!(
            "{}",
            json!({"id":id,"search":result,"references":q["references"],"cleaned":q["cleaned_images"],"keys":q["answer_keys"],"cloze":cloze})
        );
    }
    Ok(())
}
#[cfg(not(all(windows, feature = "native-ocr")))]
fn main() {
    std::process::exit(2);
}
