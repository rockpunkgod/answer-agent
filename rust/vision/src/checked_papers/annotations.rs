//! Keep a question written beside a multiple-choice row out of a grammar answer cell.
use super::{number, rows, text};
use regex::Regex;
use serde_json::{Value, json};
use std::{collections::BTreeSet, sync::LazyLock};

static NOTE: LazyLock<Regex> = LazyLock::new(|| Regex::new(
    r"(?i)^\s*[(（]?\s*([a-z]+(?:[-’'][a-z]+)*)\s*[\u3400-\u9fff][^？?。；\r\n]*[？?]"
).unwrap());
static ROW_NUMBER: LazyLock<Regex> = LazyLock::new(|| Regex::new(
    r"(?:^|[^\d])(\d{1,3})\s*[.．、)）]?\s*A\s*[.．、]"
).unwrap());

/// Require the named word to be a printed option and a question on the same
/// numbered line of the photo OCR. A question mark alone cannot relocate a mark.
fn origin(ocr: &str, option: &str) -> Option<String> {
    let word = regex::escape(option);
    let label = Regex::new(&format!(r"(?i)(?:^|[^a-z])[A-D]\s*[.．、]\s*{word}\b")).ok()?;
    let question = Regex::new(&format!(r"(?i)\b{word}\s*[\u3400-\u9fff][^？?。；\r\n]*[？?]")).ok()?;
    let mut numbers = BTreeSet::new();
    for line in ocr.lines().filter(|line| label.is_match(line) && question.is_match(line)) {
        let mut anchors = ROW_NUMBER.captures_iter(line);
        let only = anchors.next()?;
        if anchors.next().is_some() { return None; }
        numbers.insert(only[1].to_owned());
    }
    (numbers.len() == 1).then(|| numbers.into_iter().next().unwrap())
}

pub(crate) fn rebind(record: &mut Value, page: &Value) -> bool {
    let ocr = text(&page["text"]);
    let groups = rows(&record["materials"]);
    let mut changes = Vec::new();
    for (mi, material) in groups.iter().enumerate().filter(|(_, m)| m["type"] == "语法填空") {
        for (ri, item) in rows(&material["items"]).iter().enumerate() {
            let Some(note) = NOTE.captures(text(&item["correction"])) else { continue };
            let Some(n) = origin(ocr, &note[1]) else { continue };
            let mut kinds = groups.iter().filter(|other| {
                matches!(text(&other["type"]), "完形填空" | "阅读理解")
                    && rows(&other["items"]).iter().any(|row| number(row) == n)
            }).map(|other| text(&other["type"])).collect::<BTreeSet<_>>();
            if kinds.len() != 1 || number(item) == n { continue; }
            changes.push((mi, ri, n.clone(), json!({"number":n,"type":kinds.pop_first(),
                "text":note[0].trim_start_matches(['（','(']).trim(),"message_id":page["id"],
                "source_ink_ids":item["ids"]})));
        }
    }
    if changes.is_empty() { return false; }
    let mut notes = rows(&record["page_questions"]).to_vec();
    for (mi, ri, n, note) in changes {
        let item = &mut record["materials"][mi]["items"][ri];
        item["mark"] = "看不清".into();
        item["correction"] = "".into();
        item["ids"] = json!([]);
        item["evidence"] = format!("这处笔迹是第{n}题旁的提问，本空的订正尚未核实。").into();
        if !notes.contains(&note) { notes.push(note); }
    }
    record["page_questions"] = json!(notes);
    true
}
