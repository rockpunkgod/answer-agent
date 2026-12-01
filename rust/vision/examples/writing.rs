use answer_vision::{
    detector::PageOcr,
    photos::PhotoResult,
    writing::{self, binding},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{io, path::Path};
fn hash(s: &str) -> String {
    format!("{:x}", Sha256::digest(s.as_bytes()))
}
fn main() -> PhotoResult<()> {
    let data: Value = serde_json::from_reader(io::stdin().lock())?;
    let settings = |dir| writing::InventorySettings {
        base_url: "https://api.deepseek.com",
        data_dir: dir,
        side: data["side"].as_u64().unwrap() as u32,
        max_tokens: data["tokens"].as_u64().unwrap() as u32,
    };
    let mut ocr = PageOcr::open(
        Path::new(data["runtime"].as_str().unwrap()),
        Path::new(data["models"].as_str().unwrap()),
    )?;
    let mut inventories = Vec::new();
    let mut rebound = Vec::new();
    let mut direct = Vec::new();
    for raw in data["responses"].as_array().unwrap() {
        let ns = raw["images"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v["image"].as_i64().unwrap())
            .collect::<Vec<_>>();
        direct.push(
            writing::normalize(raw, &ns)
                .map(Value::from)
                .unwrap_or_else(|e| json!({"error":e.to_string()})),
        );
    }
    for job in data["jobs"].as_array().unwrap() {
        let photos = job["pictures"].as_array().unwrap();
        let words = job["words"].as_str().unwrap();
        let mut request = Vec::new();
        let settings = settings(Path::new(job["dir"].as_str().unwrap()));
        let units = writing::inventory(
            &mut ocr,
            &settings,
            photos,
            words,
            |prompt, blocks, tokens| {
                if !job["cold"].as_bool().unwrap_or(false) {
                    return Err("unexpected attempt to call a model on cache hit".into());
                }
                request.push(json!([
                    hash(prompt),
                    hash(&writing::spaced_json(blocks)),
                    tokens
                ]));
                Ok(job["raw"].clone())
            },
        )?;
        let missing = binding::missing_draft_request(&units, words);
        let mut edited = units.clone();
        let tasks = binding::units_to_tasks(&mut edited, words, &job["q"]);
        inventories.push(json!([units, request, missing, edited, tasks]));
    }
    for case in data["bind"].as_array().unwrap() {
        let mut tasks = case["tasks"].as_array().unwrap().clone();
        let ids = case["links"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(Value::as_i64)
            .collect::<Vec<_>>();
        binding::bind_writing_tasks(
            &case["question"],
            &mut tasks,
            case["scope"].as_str().unwrap(),
            &ids,
            |_| case["requests"].as_array().unwrap().clone(),
        );
        rebound.push(tasks);
    }
    let mut answers = Vec::new();
    for case in data["content"].as_array().unwrap() {
        let q = &case["question"];
        let t = &case["task"];
        let instructions = writing::content::unit_instructions(
            t,
            case["index"].as_u64().unwrap() as usize,
            case["total"].as_u64().unwrap() as usize,
        );
        let parts = writing::content::unit_content(
            &mut ocr,
            q,
            t,
            &instructions,
            data["side"].as_u64().unwrap() as u32,
            case["refs"].as_array().unwrap(),
        )?;
        answers.push(
            parts
                .as_array()
                .unwrap()
                .iter()
                .map(|p| hash(&writing::spaced_json(p)))
                .collect::<Vec<_>>(),
        );
    }
    let mut turns=Vec::new();
    for case in data["turns"].as_array().into_iter().flatten(){
        let q=&case["question"];
        let turn=writing::content::writing_turn(&mut ocr,q,&case["task"],case["study"].as_bool().unwrap_or(false),case["words"].as_str().unwrap_or(""));
        turns.push(hash(&turn));
    }
    serde_json::to_writer(
        io::stdout().lock(),
        &json!([direct, inventories, rebound, answers,turns]),
    )?;
    Ok(())
}
