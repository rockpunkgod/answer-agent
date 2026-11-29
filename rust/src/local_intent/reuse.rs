//! Reuse a first-photo scope decision only when the local reader and original pages still agree.
use super::*;
use std::{fs::File, io, path::Path};

fn hash(mut value: Value) -> String {
    value.sort_all_objects();
    format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&value).expect("JSON value"))
    )
}
fn photo_question_state(q: &Value) -> Option<String> {
    let qid = q["id"].as_i64().filter(|n| *n > 0)?;
    let parts = q["parts"].as_array()?;
    if parts.is_empty() || truthy(&q["history"]) || truthy(&q["resend"]) {
        return None;
    }
    if parts.iter().any(|p| {
        p["role"] != "student"
            || p["question_id"] != qid
            || p["id"].as_i64().is_none()
            || !matches!(s(&p["kind"]), "text" | "image")
            || truthy(&p["quote"])
            || truthy(&p["quoted"])
    }) {
        return None;
    }
    let photos: Vec<_> = parts
        .iter()
        .filter(|p| p["kind"] == "image")
        .map(|p| p["id"].as_i64())
        .collect();
    let catalog: Vec<_> = items(&q["image_catalog"])
        .iter()
        .map(|p| p["id"].as_i64())
        .collect();
    if photos.is_empty()
        || photos != catalog
        || photos.iter().collect::<HashSet<_>>().len() != photos.len()
    {
        return None;
    }
    let texts: Vec<_> = parts.iter().filter(|p| p["kind"] == "text").collect();
    let words = texts.iter().map(|p| own(p)).collect::<Vec<_>>().join(" ");
    if !direct_question(&words)
        || numbers(&words).ok()?.is_empty()
        || texts.iter().any(|p| is_quote(p).unwrap_or(true))
    {
        return None;
    }
    let mut evidence = Vec::new();
    for p in parts {
        let digest = if p["kind"] == "image" {
            let mut bytes = File::open(Path::new(p["image_path"].as_str()?)).ok()?;
            let mut sha = Sha256::new();
            io::copy(&mut bytes, &mut sha).ok()?;
            Some(format!("{:x}", sha.finalize()))
        } else {
            None
        };
        evidence.push(json!([p["id"], p["kind"], s(&p["text"]), own(p), digest]));
    }
    Some(hash(json!([qid, q["student"], evidence])))
}
pub fn read_for_intake(
    q: &mut Value,
    model: &impl LocalModel,
    previous: &Value,
    pending: &BTreeSet<u32>,
    teacher: Option<&str>,
) -> Result<Value, String> {
    if let Some(object) = q.as_object_mut() {
        object.remove("_fresh_photo_read");
    }
    let state = if pending.is_empty() && teacher.is_none_or(str::is_empty) {
        photo_question_state(q)
    } else {
        None
    };
    let reading = reading::read_request(q, model, previous, pending, teacher)?;
    if let Some(state) = state
        && reading.is_object()
        && !truthy(&reading["reused"])
        && truthy(&reading["input_sha256"])
    {
        q["_fresh_photo_read"] = json!([state, hash(reading.clone())]);
    }
    Ok(reading)
}
pub(super) fn new_photo_decision(q: &Value, model: &str, callback_hash: &str) -> Option<Value> {
    let receipt = q["_fresh_photo_read"].as_array()?;
    let reading = &q["reading"];
    if receipt.len() != 2
        || reading["model"] != model
        || !truthy(&reading["explain"])
        || reading["explain"] != reading["candidates"]
    {
        return None;
    }
    if [
        "skip",
        "ack_only",
        "writing",
        "find_wrong",
        "material_study_only",
        "resend",
        "confirms",
        "scoped_skip",
        "part_roles",
        "reused",
    ]
    .iter()
    .any(|k| truthy(&reading[*k]))
    {
        return None;
    }
    if receipt[0] != photo_question_state(q)? || receipt[1] != hash(reading.clone()) {
        return None;
    }
    Some(
        json!({"category":1,"label":"新题","model":model,"action":"PLAN","input_sha256":callback_hash,"reused":false,
        "route_receipt":{"source":"read_request","skipped":"local_intent.classify","question_id":q["id"],"photo_state":receipt[0],"reading_input":reading["input_sha256"],"reading_result":receipt[1],"callback_input":callback_hash}}),
    )
}
