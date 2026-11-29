//! Preserve printed A–G ownership across adjacent photos from the same question.
use regex::Regex;
use serde_json::Value;
use std::{collections::BTreeMap, sync::LazyLock};

static HEADING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"七选五|选项中有两项为多余选项|第二节\s*[（(]\s*共\s*5\s*小题").unwrap()
});
static BEGIN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?m)^\s*A[.．、]\s*").unwrap());
static FOOTER: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\n[ \t]*(?:【|第\s*\d+\s*页|[-—]\s*\d+\s*[-—])").unwrap());
static NEXT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"第[一二三四五六七八九]+(?:部分|节)|阅读下面|读下而").unwrap());
static MARK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"([A-G])[.．、]\s*").unwrap());
static SENTENCE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"^[A-Z][^\u{4e00}-\u{9fff}]*[.!?][”’"]?$"#).unwrap());

fn markers(text: &str) -> Vec<(usize, usize, u8)> {
    MARK.find_iter(text)
        .filter(|m| m.start() == 0 || !text.as_bytes()[m.start() - 1].is_ascii_alphabetic())
        .map(|m| (m.start(), m.end(), m.as_str().as_bytes()[0]))
        .collect()
}

pub fn split_gap_options(first: &str, following: &str) -> Option<BTreeMap<char, String>> {
    let heading = HEADING.find_iter(first).last()?;
    let section = &first[heading.end()..];
    let begin = BEGIN
        .find_iter(section)
        .filter(|m| {
            section
                .as_bytes()
                .get(m.end())
                .is_some_and(u8::is_ascii_uppercase)
        })
        .last()?;
    let first = &section[begin.start()..];
    let foot = FOOTER.splitn(first, 2).next()?;
    let top = NEXT.splitn(following.trim_start(), 2).next()?;
    let (left, right) = (markers(foot), markers(top));
    let prefix: Vec<u8> = left.iter().map(|&(_, _, c)| c).collect();
    let tail: Vec<u8> = right.iter().map(|&(_, _, c)| c).collect();
    let rest = b"ABCDEFG".strip_prefix(prefix.as_slice())?;
    if prefix.is_empty()
        || rest.is_empty()
        || tail.first() != rest.first()
        || !top[..right.first()?.0].trim().is_empty()
    {
        return None;
    }
    let mut sorted = tail.clone();
    sorted.sort_unstable();
    if sorted != rest {
        return None;
    }
    let mut options = BTreeMap::new();
    for (text, labels) in [(foot, left), (top, right)] {
        for (i, &(_, end, c)) in labels.iter().enumerate() {
            let next = labels.get(i + 1).map(|v| v.0).unwrap_or(text.len());
            let choice = text[end..next]
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ");
            if !SENTENCE.is_match(&choice) {
                return None;
            }
            options.insert(char::from(c), choice);
        }
    }
    Some(options)
}

pub fn bind_gap_options(question: &Value, task: &Value) -> Value {
    if task["type"] != "七选五" {
        return task.clone();
    }
    let (Some(photos), Some(selected)) = (
        question["image_catalog"].as_array(),
        task["images"].as_array(),
    ) else {
        return task.clone();
    };
    for value in selected {
        let Some(n) = value.as_i64() else {
            continue;
        };
        let Some(next) = n.checked_add(1) else {
            continue;
        };
        if selected.iter().any(|v| v == next) {
            continue;
        }
        let page = |n| photos.iter().rev().find(|p| p["image_number"] == n);
        let (Some(p), Some(q)) = (page(n), page(next)) else {
            continue;
        };
        if !p["question_id"].is_null()
            && p["question_id"] == q["question_id"]
            && split_gap_options(
                p["text"].as_str().unwrap_or(""),
                q["text"].as_str().unwrap_or(""),
            )
            .is_some()
        {
            let mut result = task.clone();
            let mut images = Vec::new();
            for k in selected {
                if !images.contains(k) {
                    images.push(k.clone());
                }
            }
            images.push(next.into());
            result["images"] = images.into();
            return result;
        }
    }
    task.clone()
}
