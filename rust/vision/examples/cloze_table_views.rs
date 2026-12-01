//! Private replay of the exact photographed cloze rows before any U2 transport.
use answer_vision::{
    cloze_table::{locate, reading},
    detector::PageOcr,
    photos::{self, PhotoResult},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    env,
    io::{self, BufRead},
    path::Path,
};
fn hash(s: &[u8]) -> String {
    format!("{:x}", Sha256::digest(s))
}
fn main() -> PhotoResult<()> {
    let paths = env::args().skip(1).collect::<Vec<_>>();
    let [library, model] = paths.as_slice() else {
        return Err("expected runtime and model directory".into());
    };
    let mut ocr = PageOcr::open(Path::new(library), Path::new(model))?;
    for line in io::stdin().lock().lines() {
        let path: String = serde_json::from_str(&line?)?;
        let (_, image) = ocr.upright(&photos::load(Path::new(&path))?)?;
        let image = photos::thumbnail(&image, 2048);
        let rows = ocr.rows(&image, false, false)?;
        let value = if let Some(t) = locate(&mut ocr, &image, &rows)? {
            let (strips, located) = reading::printed_blanks(&image, &rows, &t);
            let mut marks = json!({});
            for (n, [a, b]) in &t.closeups {
                marks[n.to_string()] =
                    json!([hash(a.as_raw()), hash(b.as_raw()), reading::written_b(a)?]);
            }
            json!({"range":[t.numbers.start,t.numbers.end],"bounds":t.passage_bounds,"marks":marks,"excerpts":strips.as_ref().map(|i|hash(i.as_raw())),"located":located})
        } else {
            Value::Null
        };
        println!("{}", value);
    }
    Ok(())
}
