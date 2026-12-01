use answer_vision::{
    detector::PageOcr,
    grade_inputs,
    photos::{self, PhotoResult},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{io, path::Path};
fn hash(s: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(s))
}
fn main() -> PhotoResult<()> {
    let input: Value = serde_json::from_reader(io::stdin().lock())?;
    let mut ocr = PageOcr::open(
        Path::new(input["runtime"].as_str().unwrap()),
        Path::new(input["models"].as_str().unwrap()),
    )?;
    let mut output = Vec::new();
    for path in input["paths"].as_array().unwrap() {
        let image = photos::load(Path::new(path.as_str().unwrap()))?;
        let (_, image) = ocr.upright(&image)?;
        let image = photos::thumbnail(&image, 2048);
        let prep = grade_inputs::prepare(&mut ocr, &image)?;
        let labelled = grade_inputs::labelled(&prep.red, &prep.boxes);
        let views = grade_inputs::halves(&prep.student)?.map(hash);
        let markings = grade_inputs::halves(if prep.boxes.is_empty() {
            &image
        } else {
            &labelled
        })?
        .map(hash);
        let mut singles = Vec::new();
        for id in 1..=prep.boxes.len() {
            let (prompt, body) = prep.mark_view(&image, id, true)?;
            singles.push(json!([hash(prompt), hash(body), hash(prep.hand_view(id)?)]));
        }
        output.push(json!([
            prep.boxes,
            prep.context,
            hash(labelled.as_raw()),
            views,
            markings,
            singles
        ]));
    }
    serde_json::to_writer(io::stdout().lock(), &output)?;
    Ok(())
}
