//! Recover a text-only essay follow-up from the student's delivered plan and its exact source spans.
use super::{rows, text, truthy};
use regex::Regex;
use serde_json::{Value, json};
use std::{collections::BTreeSet, sync::LazyLock};
static POINTS_BACK: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:这|那|上|前|刚才(?:的)?|之前(?:的)?)(?:一|两|几)?篇|我(?:上次|前面|刚才)写的|原稿|刚才你说").unwrap()
});
static AGAIN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"直接.{0,8}(?:构思|改写|帮我写|帮我改)|接着|沿用|刚才|还是这篇").unwrap()
});
static NEW_PAPER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?:换|另|再来)(?:一|了|个)?(?:篇|道|个题|个话题)|新(?:的一|的)?(?:题|作文)|重新出题",
    )
    .unwrap()
});
fn title<'a>(task: &'a Value) -> &'a str {
    let t = text(&task["material"]).trim();
    let kind = text(&task["type"]);
    t.strip_prefix(kind)
        .map(|s| s.trim_start_matches(['·', '：', ':', ' ', '-', '—']))
        .unwrap_or(t)
        .trim()
}
fn plan(h: &Value) -> Vec<Value> {
    let p = match &h["plan"] {
        Value::String(s) => serde_json::from_str(s).unwrap_or(Value::Null),
        v => v.clone(),
    };
    if p.is_object() {
        rows(&p["tasks"]).to_vec()
    } else {
        rows(&p).to_vec()
    }
}
fn paper_roles(p: &Value) -> bool {
    matches!(text(&p["role"]), "draft" | "prompt" | "material")
}
fn generic_title(name: &str) -> bool {
    matches!(name, "" | "全文" | "作文" | "作文批改" | "写作" | "原文" | "这篇文章" | "学生习作" | "学生作文")
}
fn same_subject(a: &Value, b: &Value) -> bool {
    !generic_title(title(a)) && title(a) == title(b) && a["type"] == b["type"]
}
pub fn restore(q: &Value, t: &mut Value) -> bool {
    let kind = text(&t["type"]);
    if !matches!(kind, "读后续写" | "应用文")
        || truthy(&t["unit"])
        || truthy(&t["images"])
        || truthy(&q["resend"])
        || rows(&t["writing_sources"]).iter().any(paper_roles)
    {
        return false;
    }
    let current = rows(&q["parts"]);
    if current.is_empty()
        || current.iter().any(|p| {
            p["kind"] != "text"
                || truthy(&p["quote"])
                || truthy(&p["quoted"])
                || p["role"] == "context"
        })
    {
        return false;
    }
    let asked = current
        .iter()
        .map(|p| text(p.get("student_text").unwrap_or(&p["text"])))
        .collect::<Vec<_>>()
        .join("\n");
    if asked.is_empty() || NEW_PAPER.is_match(&asked) {
        return false;
    }
    let follows = POINTS_BACK.is_match(&asked);
    let hist = rows(&q["history"]);
    let previous = hist.iter().rev().find(|h| {
        matches!(text(&h["status"]), "HUMAN" | "SENT")
            && (!truthy(&h["partial"]) || truthy(&h["delivered"]))
    });
    let Some(latest) = previous else { return false };
    let latest_plan = plan(latest);
    let same_latest = latest_plan.iter().any(|p| same_subject(t, p));
    if !(follows && (same_latest || matches!(q["intent"]["category"].as_i64(), Some(2..=6)))
        || same_latest && AGAIN.is_match(&asked))
    {
        return false;
    }
    let catalog = rows(&q["image_catalog"]);
    let mut candidates = vec![];
    for h in hist.iter().rev() {
        if !matches!(text(&h["status"]), "HUMAN" | "SENT")
            || truthy(&h["partial"]) && !truthy(&h["delivered"])
        {
            continue;
        }
        let tasks = plan(h);
        let [p] = tasks.as_slice() else { continue };
        if p["type"] != kind {
            continue;
        }
        let refs = rows(&p["writing_sources"])
            .iter()
            .filter(|r| paper_roles(r))
            .collect::<Vec<_>>();
        if refs.is_empty() {
            continue;
        }
        // The saved character offsets refer to these message IDs, never to the old catalog ordinals.
        let mut pages = BTreeSet::new();
        let mut bindings = Vec::new();
        for r in refs {
            let Some(page) = catalog
                .iter()
                .find(|v| v["id"] == r["id"] && v["question_id"] == h["id"])
            else {
                break;
            };
            let Some(page_no) = page["image_number"].as_u64() else {
                break;
            };
            let Some((lo, hi)) = r["span"][0].as_u64().zip(r["span"][1].as_u64()) else {
                break;
            };
            if lo >= hi || hi > text(&page["text"]).chars().count() as u64 {
                break;
            }
            pages.insert(page_no);
            bindings.push(r.clone());
        }
        if bindings.len()
            != rows(&p["writing_sources"])
                .iter()
                .filter(|v| paper_roles(v))
                .count()
            || !bindings.iter().any(|r| r["role"] == "prompt")
            || !bindings.iter().any(|r| r["role"] == "draft")
        {
            continue;
        }
        let exact = same_subject(t, p);
        let direct_generic = std::ptr::eq(h, latest)
            && follows
            && generic_title(title(t))
            && matches!(q["intent"]["category"].as_i64(), Some(2..=6));
        if exact || direct_generic {
            candidates.push((h, pages, bindings));
        }
    }
    let Some((prior, pages, bindings)) = candidates.first() else {
        return false;
    };
    if candidates
        .iter()
        .any(|(_, p, b)| p != pages || b != bindings)
    {
        return false;
    }
    // A fresh plan and a persisted request-only plan can enter through different entry points.
    let mut source = bindings.clone();
    for p in current {
        if let (Some(id), raw) = (p["id"].as_i64(), text(&p["text"]))
            && !raw.trim().is_empty()
        {
            source.push(json!({"role":"request","id":id,"span":[0,raw.chars().count()]}));
        }
    }
    t["images"] = json!(pages);
    t["writing_sources"] = source.into();
    t["writing_history"] = json!([prior["id"]]);
    t["_writing_followup_source"] = prior["id"].clone();
    true
}
