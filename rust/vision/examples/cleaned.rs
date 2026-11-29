use answer_vision::{clean_png, photos::PhotoResult};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, io, path::PathBuf};
fn main() -> PhotoResult<()> {
    let paths: Vec<PathBuf> = serde_json::from_reader(io::stdin().lock())?;
    let mut result = Vec::new();
    for path in paths {
        let raw: Value = serde_json::from_slice(&fs::read(path)?)?;
        let photo = STANDARD.decode(
            raw["eraseEnhanceImg"]
                .as_str()
                .ok_or("missing returned photo")?,
        )?;
        let (png, rgb) = clean_png::cleaned_raster(&photo)?;
        result.push(json!([
            format!("{:x}", Sha256::digest(png)),
            format!("{:x}", Sha256::digest(rgb.as_raw()))
        ]));
    }
    serde_json::to_writer(io::stdout().lock(), &result)?;
    Ok(())
}
