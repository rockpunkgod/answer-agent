//! Join old, split preview rows before locating a reader cursor on a forwarded conversation.
use super::fingerprint::text_key;
use regex::Regex;
use serde_json::Value;
use std::sync::LazyLock;
static TITLE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"的聊天记录\s*$|^聊天记录\s*$").unwrap());
static PREVIEW: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\S{1,24}\s*[:：]").unwrap());

pub fn collapse_cards(newest_first: &[Value]) -> Vec<Value> {
    let rows = newest_first.iter().rev().collect::<Vec<_>>();
    let mut out = vec![];
    let mut i = 0;
    while i < rows.len() {
        let row = rows[i];
        let text = row["text"].as_str().unwrap_or_default();
        if row["kind"] == "text" && TITLE.is_match(text) {
            let mut end = i + 1;
            let mut lines = vec![text];
            while end < rows.len() && rows[end]["kind"] == "text" {
                let line = rows[end]["text"].as_str().unwrap_or_default();
                if !PREVIEW.is_match(line) {
                    break;
                }
                lines.push(line);
                end += 1;
            }
            if end > i + 1 {
                let text = lines.join("\n");
                let key = text_key(&text);
                i = end;
                if rows.get(end).is_some_and(|next| {
                    next["kind"] == "record"
                        && next["side"] == row["side"]
                        && next["fingerprint"] == key
                }) {
                    continue;
                }
                let mut merged = rows[end - 1].clone();
                merged["side"] = row["side"].clone();
                merged["kind"] = "record".into();
                merged["sender"] = row["sender"].as_str().unwrap_or_default().into();
                merged["text"] = text.into();
                merged["fingerprint"] = key.into();
                out.push(merged);
                continue;
            }
        }
        out.push(row.clone());
        i += 1;
    }
    out.reverse();
    out
}
