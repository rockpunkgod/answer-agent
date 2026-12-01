use answer_vision::{
    checked_papers as papers, detector::PageOcr, photo_fragments, photos::PhotoResult,
    reading_print,
};
use serde_json::{Value, json};
use std::{collections::HashSet, fs::File, io, path::Path};

fn main() -> PhotoResult<()> {
    let job: Value = serde_json::from_reader(io::stdin().lock())?;
    let path = |key: &str| Path::new(job[key].as_str().unwrap());
    let mut ocr = PageOcr::open(path("runtime"), path("models"))?;
    let bank: Value = serde_json::from_reader(File::open(path("bank"))?)?;
    let cloze: Value = serde_json::from_reader(File::open(path("cloze"))?)?;
    let mut out = Vec::new();
    for row in job["cases"].as_array().unwrap() {
        let mut catalog = row["catalog"].as_array().cloned().unwrap_or_default();
        let ids: HashSet<i64> = serde_json::from_value(row["batch"].clone()).unwrap_or_default();
        photo_fragments::restore_crops(&mut catalog, &ids, path("thumbs"));
        let grade = papers::restore_grading(&mut ocr, &bank, &cloze, &row["grade"], &catalog);
        let plan = papers::photo_only_plan(&bank, &row["question"]);
        let mut supplement = Vec::new();
        if let Some(numbers) = row["numbers"].as_array() {
            let wanted: HashSet<i32> = numbers.iter().map(|v| v.as_i64().unwrap() as i32).collect();
            for _ in 0..3 {
                for missing in [true, false] {
                    supplement.push(reading_print::supplement(
                        &mut ocr,
                        &catalog,
                        &wanted,
                        &[],
                        missing,
                    ));
                }
            }
        }
        out.push(json!({"catalog":catalog,"grade":grade,"plan":plan,"supplement":supplement}));
    }
    serde_json::to_writer(io::stdout().lock(), &out)?;
    Ok(())
}
