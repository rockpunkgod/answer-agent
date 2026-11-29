use answer_vision::{ink, photos};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{error::Error, io, path::Path};
fn main() -> Result<(), Box<dyn Error + Send + Sync>> {
    let data: Value = serde_json::from_reader(io::stdin().lock())?;
    let mut result = Vec::new();
    let mut ocr = if data["special"] == true {
        Some(answer_vision::detector::PageOcr::open(
            Path::new(data["runtime"].as_str().unwrap()),
            Path::new(data["models"].as_str().unwrap()),
        )?)
    } else {
        None
    };
    let bank = if let Some(path) = data["bank"].as_str() {
        serde_json::from_reader(std::fs::File::open(path)?)?
    } else {
        Value::Null
    };
    for (index, p) in data["photos"].as_array().unwrap().iter().enumerate() {
        let path = Path::new(p.as_str().unwrap());
        if data["margin"].is_array() {
            let round = &data["margin"][index];
            let mut record = round["grade"].clone();
            let lookup: Vec<Value> = round["receipt"].as_array().unwrap().clone();
            let engine = ocr.as_mut().unwrap();
            let mut used = Vec::new();
            let updated = answer_vision::stacked_margin::review(
                engine,
                &mut record,
                path,
                Path::new(round["data_dir"].as_str().unwrap()),
                round["key"].as_str().unwrap(),
                true,
                std::time::Duration::from_secs(60),
                None,
                |_, im, _| {
                    used.push(json!([
                        im.dimensions(),
                        format!("{:x}", Sha256::digest(im.as_raw()))
                    ]));
                    Ok(lookup[used.len() - 1].clone())
                },
            )?;
            result.push(json!([updated, used, record]));
            continue;
        }
        if data["gate"] == true {
            let engine = ocr.as_mut().unwrap();
            let has = ink::has_marks(engine, path, 1600)?;
            let mut reuse = Vec::new();
            for prior in data["priors"][index].as_array().unwrap() {
                reuse.push(ink::can_reuse_grade(prior, path)?);
            }
            result.push(json!([has, reuse]));
            continue;
        }
        let mut photo = photos::load(path)?;
        let mut ink = ink::detect(&photo)?;
        if let Some(engine) = ocr.as_mut() {
            if data["archives"].is_array() {
                let (_, rotated) = engine.upright(&photo)?;
                photo = photos::thumbnail(&rotated, 2048);
                ink = ink::detect(&photo)?;
            }
            let desk = answer_vision::desk::recover(engine, &photo, &mut ink)?;
            let bottom = answer_vision::bottom::find(engine, &photo, &ink)?;
            if let Some(rounds) = data["archives"][index].as_array() {
                let digest = answer_vision::checked_papers::fingerprint(path)?;
                let mut updated = Vec::new();
                for original in rounds {
                    let mut record = original.clone();
                    if let Some(d) = &desk {
                        answer_vision::desk::reconcile(
                            &mut record,
                            &bank,
                            &digest,
                            d,
                            original.get("desk_ink").is_none(),
                        );
                    }
                    let first_id = record["red_marks"].as_i64().unwrap_or_default() + 1;
                    answer_vision::bottom::apply(&mut record, bottom.as_ref(), first_id);
                    updated.push(record);
                }
                result.push(json!(updated));
                continue;
            }
            let desk = desk.map(|d| d.to_record());
            let bottom=bottom.map(|c|json!({"number":c.number,"student":c.student,"letter":c.letter,"boxes":c.boxes}));
            result.push(json!([
                format!("{:x}", Sha256::digest(ink.mask.as_raw())),
                desk,
                bottom
            ]));
            continue;
        }
        let boxes = ink::red_marks(&ink.mask)?;
        let (student, marks) = ink::separate(&photo, &ink.mask)?;
        let hash = |s: &[u8]| format!("{:x}", Sha256::digest(s));
        result.push(json!([
            ink.colour,
            ink.recovered_sparse,
            hash(ink.mask.as_raw()),
            boxes,
            hash(student.as_raw()),
            hash(marks.as_raw())
        ]));
    }
    serde_json::to_writer(io::stdout().lock(), &json!(result))?;
    Ok(())
}
