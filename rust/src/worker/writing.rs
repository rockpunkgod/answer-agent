use super::reading::WRITING;
use super::{items, s, truthy};
use regex::Regex;
use serde_json::Value;
use std::{collections::HashSet, sync::LazyLock};

pub(crate) static OBJECTIVE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"语法填空|完形|七选五|阅读理解|选择题|第\s*\d+\s*(?:题|空)").unwrap()
});
static LIMITED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:\d+|[一二两三四五六七八九十])篇|(?:只|仅)(?:看|讲|改|批|要)").unwrap()
});
static PAST: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"上次|上周|昨天|之前|下次|已经|改过|讲过").unwrap());
static CORRECT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:作文|习作|应用文|续写).{0,10}(?:需要|请|帮|麻烦).{0,6}(?:改|批|看|讲)|(?:请|帮|麻烦|老师).{0,12}(?:批改|改下|改改|看下|讲讲).{0,10}(?:作文|习作|应用文|续写)").unwrap()
});
static STUDY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"素材|语料|好词|好句|词块|句型").unwrap());
static DRAFT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"批改|打分|评分|评讲|润色|改写这|帮.{0,8}(?:改|写一篇)|我(?:自己)?写的|我的(?:文章|作文|续写|习作)|[这那]篇(?:文章|作文|续写|习作).{0,10}(?:看|改|写)|[这那](?:篇|封|段).{0,12}(?:看看|看下|看一下|对不对|怎么样|有没有)|帮.{0,5}(?:看看|看下|看一下).{0,10}(?:这篇|这封|这段|作文|习作)|给.{0,6}(?:范文|分数)").unwrap()
});
static HOW: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"怎么|怎样|如何|哪些|哪[些句个]|最重要").unwrap());
static LEARN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"积累|挑选|筛选|摘抄|整理|记忆|背|怎么选|怎么记|最重要的部分").unwrap()
});

fn student(p: &Value) -> &str {
    s(p.get("student_text").unwrap_or(&p["text"]))
}
pub fn request_parts(q: &Value) -> Vec<&Value> {
    let parts = items(&q["parts"]);
    let mut fresh: Vec<_> = parts
        .iter()
        .filter(|p| p["kind"] == "text" && p["role"] != "context")
        .collect();
    let own = fresh
        .iter()
        .map(|p| student(p))
        .collect::<Vec<_>>()
        .join("\n");
    if LIMITED.is_match(&own)
        || !parts.iter().any(|p| p["kind"] == "image")
        || OBJECTIVE.is_match(&own) && !WRITING.is_match(&own)
    {
        return fresh;
    }
    fresh.extend(parts.iter().filter(|p| {
        p["kind"] == "text"
            && p["role"] == "context"
            && !PAST.is_match(s(&p["text"]))
            && CORRECT.is_match(s(&p["text"]))
    }));
    fresh
}
pub fn words(q: &Value) -> String {
    request_parts(q)
        .iter()
        .map(|p| student(p))
        .collect::<Vec<_>>()
        .join("\n")
}
pub fn current_photos(q: &Value) -> Vec<&Value> {
    let ids = items(&q["parts"])
        .iter()
        .filter(|p| p["kind"] == "image")
        .filter_map(|p| p["id"].as_i64())
        .collect::<HashSet<_>>();
    items(&q["image_catalog"])
        .iter()
        .filter(|p| p["id"].as_i64().is_some_and(|id| ids.contains(&id)))
        .collect()
}
pub fn writing_intent(q: &Value) -> bool {
    let own = words(q);
    if OBJECTIVE.is_match(&own) && !WRITING.is_match(&own) {
        return false;
    }
    truthy(&q["reading"]["draft_language_review"])
        || WRITING.is_match(&own)
        || current_photos(q)
            .iter()
            .any(|p| WRITING.is_match(s(&p["text"])))
}
pub fn material_study_request(q: &Value) -> bool {
    let reading = if truthy(&q["reading"]) {
        &q["reading"]
    } else {
        &q["intent"]["reading"]
    };
    if let Some(prior) = reading.get("material_study_only") {
        return prior == true;
    }
    let text = words(q);
    STUDY.is_match(&text)
        && !OBJECTIVE.is_match(&text)
        && !DRAFT.is_match(&text)
        && HOW.is_match(&text)
        && LEARN.is_match(&text)
}
