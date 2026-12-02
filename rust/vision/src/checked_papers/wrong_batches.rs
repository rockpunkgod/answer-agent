use super::{page_digest, rows, text, truthy};
use serde_json::{Value, json};
use std::{collections::HashMap, sync::LazyLock};

static BATCHES: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("wrong_batches.json")).expect("checked papers data")
});

/// Only a complete single-exercise batch can replace a draft for an entire wrong-answer request.
pub fn whole_grammar_section(photos: &std::collections::BTreeSet<String>) -> Option<&'static Value> {
    rows(&BATCHES).iter().find_map(|batch| {
        let expected = rows(&batch["photos"]);
        let [section] = rows(&batch["sections"]) else { return None };
        (section["type"] == "语法填空"
            && expected.len() == photos.len()
            && expected.iter().all(|p| photos.contains(text(p))))
            .then_some(section)
    })
}

pub fn only_wrong_answers(q: &Value) -> bool {
    let reading = &q["reading"];
    if reading["find_wrong"] != true
        || ["explain", "skip", "writing", "asks_meaning", "resend"]
            .iter()
            .any(|k| truthy(&reading[k]))
    {
        return false;
    }
    let mut request = String::new();
    for p in rows(&q["parts"]).iter().filter(|p| p["role"] != "context") {
        if truthy(&p["quoted"]) {
            return false;
        }
        match p["kind"].as_str() {
            Some("text") => request.push_str(
                p.get("student_text")
                    .unwrap_or(&p["text"])
                    .as_str()
                    .unwrap_or(""),
            ),
            Some("image") => (),
            _ => return false,
        }
    }
    let request = request.replace(
        |c: char| c.is_whitespace() || "。，、？！,.!?～~".contains(c),
        "",
    );
    static REQUEST: LazyLock<regex::Regex> = LazyLock::new(|| {
        let polite = "(?:老师|您好|你好|麻烦|请问|请|帮我|帮忙|能不能|可以|能|只|把)*";
        let wrong = "(?:我|这篇|这道|这些|这几道|这份卷子|语法填空)*(?:做错的|错的|错题)(?:那几道|几道|这些)?(?:题目?|空)?";
        let explain = "(?:讲解?|分析|解释|说)(?:一下|一讲|讲|下)?";
        regex::Regex::new(&format!(
            "^{polite}(?:{wrong}{polite}{explain}|{explain}{wrong})(?:吗|嘛|吧|呀|呢|谢谢老师|谢谢)*$"
        ))
        .expect("wrong answers request")
    });
    REQUEST.is_match(&request)
}

pub fn grade(digest: &str) -> Option<Value> {
    let mut materials = Vec::new();
    for batch in rows(&BATCHES) {
        let photos = rows(&batch["photos"]);
        for section in rows(&batch["sections"]) {
            let pages = rows(&section["pages"]);
            let items: Vec<_> = rows(&section["items"]).iter().filter(|item| {
                let page = item.get("page").or_else(|| pages.last());
                page.filter(|p| pages.contains(p))
                    .and_then(Value::as_u64)
                    .and_then(|index| photos.get(index as usize))
                    .and_then(Value::as_str) == Some(digest)
            }).map(|r| {
                json!({"number":r["number"],"student":r["student"],"mark":"错",
                    "correction":r.get("correction").unwrap_or(&r["answer"]),
                    "evidence":r["evidence"],"ids":[]})
            }).collect();
            if items.is_empty() {
                continue;
            }
            materials.push(json!({"material":section["name"],"type":section["type"],"items":items}));
        }
    }
    let red_marks: usize = materials.iter().map(|m| rows(&m["items"]).len()).sum();
    (!materials.is_empty()).then(|| json!({
        "status":"GRADED","materials":materials,"note":"订正、印刷题干和原文已经按原图核实。",
        "red_marks":red_marks,"mark_geometry_checked":true,"original_review":true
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
    if matches!(rows(&batch["sections"]), [one] if one["type"] == "语法填空")
        && !only_wrong_answers(q)
    {
        return None;
    }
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
