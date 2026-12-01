use answer_vision::{ocr::Recognizer, photos::load};
use serde_json::{Value, json};
use std::{error::Error, io, path::Path};
fn main() -> Result<(), Box<dyn Error + Send + Sync>> {
    let input: Value = serde_json::from_reader(io::stdin().lock())?;
    let mut engine = Recognizer::open(
        Path::new(input["runtime"].as_str().unwrap()),
        Path::new(input["models"].as_str().unwrap()),
    )?;
    let mut result = Vec::new();
    for jobs in input["jobs"].as_array().unwrap() {
        let crops = jobs
            .as_array()
            .unwrap()
            .iter()
            .map(|x| load(Path::new(x.as_str().unwrap())))
            .collect::<Result<Vec<_>, _>>()?;
        let mut runs = Vec::new();
        for cls in [false, true] {
            runs.push(engine.recognize(&mut crops.clone(), cls)?);
        }
        result.push(runs);
    }
    serde_json::to_writer(io::stdout().lock(), &json!(result))?;
    Ok(())
}
