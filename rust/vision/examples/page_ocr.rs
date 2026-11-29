use answer_vision::{detector::PageOcr, photos::load};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{error::Error, io, path::Path};
fn main() -> Result<(), Box<dyn Error + Send + Sync>> {
    let data: Value = serde_json::from_reader(io::stdin().lock())?;
    let mut ocr = PageOcr::open(
        Path::new(data["runtime"].as_str().unwrap()),
        Path::new(data["models"].as_str().unwrap()),
    )?;
    let mut result = Vec::new();
    for j in data["jobs"].as_array().unwrap() {
        let p = load(Path::new(j[0].as_str().unwrap()))?;
        if data["handoff"] == true {
            let (angle, upright) = ocr.upright(&p)?;
            let small = answer_vision::photos::thumbnail(&upright, 2200);
            let text =
                answer_vision::paper::paper_text(&ocr.rows(&small, false, false)?, small.width());
            result.push(json!([
                angle,
                format!("{:x}", Sha256::digest(upright.as_raw())),
                format!("{:x}", Sha256::digest(text.as_bytes())),
                text.chars().count()
            ]));
        } else if data["regions"] == true {
            let regions = ocr.regions(&p, j[2].as_bool().unwrap())?;
            let encoded: Vec<_> = regions
                .crops
                .iter()
                .zip(regions.quads)
                .map(|(crop, quad)| {
                    json!([
                        crop.dimensions(),
                        format!("{:x}", Sha256::digest(crop.as_raw())),
                        quad
                    ])
                })
                .collect();
            result.push(json!(encoded));
        } else {
            result.push(json!(ocr.rows(
                &p,
                j[1].as_bool().unwrap(),
                j[2].as_bool().unwrap()
            )?));
        }
    }
    serde_json::to_writer(io::stdout().lock(), &json!(result))?;
    Ok(())
}
