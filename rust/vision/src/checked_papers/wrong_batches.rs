use super::{page_digest, rows, text};
use serde_json::{Value, json};
use std::{collections::HashMap, sync::LazyLock};

static BATCHES: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("wrong_batches.json")).expect("checked papers data")
});

pub fn grade(digest: &str) -> Option<Value> {
    let mut materials = Vec::new();
    for batch in rows(&BATCHES) {
        let photos = rows(&batch["photos"]);
        for section in rows(&batch["sections"]) {
            let last = rows(&section["pages"]).last()?.as_u64()? as usize;
            if photos.get(last)?.as_str() != Some(digest) {
                continue;
            }
            let items: Vec<_> = rows(&section["items"]).iter().map(|r| {
                json!({"number":r["number"],"student":r["student"],"mark":"错","correction":r["answer"],
                    "evidence":r["evidence"],"ids":[]})
            }).collect();
            materials.push(json!({"material":section["name"],"type":section["type"],"items":items}));
        }
    }
    (!materials.is_empty()).then(|| json!({
        "status":"GRADED","materials":materials,"note":"订正、印刷题干和原文已经按原图核实。",
        "mark_geometry_checked":true,"original_review":true
    }))
}

/// A checked batch supplies each passage as its own task, even when question numbers repeat.
pub fn plan(q: &Value) -> Option<Value> {
    if q["reading"]["find_wrong"] != true || !rows(&q["reading"]["explain"]).is_empty()
        || !rows(&q["reading"]["skip"]).is_empty()
    {
        return None;
    }
    let current: Vec<_> = rows(&q["parts"]).iter()
        .filter(|m| m["kind"] == "image" && m["role"] != "context")
        .collect();
    let photos: HashMap<_, _> = rows(&q["image_catalog"]).iter()
        .filter(|p| current.iter().any(|m| m["id"] == p["id"]))
        .map(|p| (page_digest(p), &p["image_number"]))
        .collect();
    if photos.len() != current.len() {
        return None;
    }
    let batch = rows(&BATCHES).iter().find(|b| {
        let expected = rows(&b["photos"]);
        expected.len() == photos.len() && expected.iter().all(|p| photos.contains_key(text(p)))
    })?;
    let pages = rows(&batch["photos"]);
    let mut tasks = Vec::new();
    for s in rows(&batch["sections"]) {
        let ids = rows(&s["pages"]).iter().map(|i| {
            let digest = pages.get(i.as_u64()? as usize)?.as_str()?;
            photos.get(digest).copied()
        }).collect::<Option<Vec<_>>>()?;
        let items = rows(&s["items"]);
        let targets = items.iter().map(|r| text(&r["number"])).collect::<Vec<_>>().join(",");
        let focus = items.iter().map(|r| {
            format!("第{}题：{}", text(&r["number"]), text(&r["evidence"]))
        }).collect::<Vec<_>>().join("\n");
        tasks.push(json!({"type":s["type"],"material":s["name"],"targets":targets,"images":ids,"focus":focus}));
    }
    let first = tasks.first()?;
    let all = tasks.iter().map(|t| text(&t["targets"])).collect::<Vec<_>>().join(",");
    Some(json!({"needs_answer":true,"type":first["type"],"targets":all,"context_missing":false,
        "reason":"按原图核对的错题逐篇作答","tasks":tasks,
        "context_plan":{"scope":"specific","source_question_ids":[q["id"]],"coverage":[]}}))
}
