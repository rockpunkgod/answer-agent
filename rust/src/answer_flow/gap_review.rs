//! Verify each insertion against its own printed neighbours and restore just the disputed explanation.
use super::*;
use crate::{
    config::truthy,
    segments::{self, summary::ITEM},
    service::question_review::summary::{conclusions, sections},
};
use serde_json::json;
use std::collections::{HashMap, HashSet};

pub fn prepare(q: &Value, t: &mut Value, numbers: &BTreeSet<String>) -> (Value, Value) {
    let selected = set(&t["images"]);
    let photos = list(&q["image_catalog"])
        .iter()
        .filter(|p| {
            p["image_number"]
                .as_i64()
                .is_some_and(|i| selected.contains(&i))
        })
        .collect::<Vec<_>>();
    if selected.is_empty()
        || selected
            != photos
                .iter()
                .filter_map(|p| p["image_number"].as_i64())
                .collect()
    {
        return (json!({}), json!({}));
    }
    let sheet = evidence::matched_gap_sheet(&photos);
    t["_gap_photo_print"] = json!([
        selected,
        sheet.and_then(|s| evidence::printed_gap_items(s, &BTreeSet::new()))
    ]);
    let items = sheet
        .and_then(|s| evidence::printed_gap_items(s, numbers))
        .unwrap_or(json!({}));
    let facts = sheet
        .map(|s| evidence::checked_gap_reasoning(s, &items))
        .unwrap_or(json!({}));
    (items, facts)
}
fn tokens(s: &str) -> Vec<String> {
    words("[a-z]+", &s.to_lowercase())
}
fn printed_claims(part: &str, n: &str, item: &Value, items: &Value, l: &str) -> Vec<String> {
    let bank = &item["options"];
    let mut reasons = vec![];
    for m in rx(options::ROW_QUOTE).captures_iter(part).flatten() {
        if let Some(actual) = options::other_row(bank, &m[1], &tokens(&m[2])) {
            let span = m.get(0).unwrap();
            if options::asserts(part, span.start(), span.end()) {
                reasons.push(format!("把 {actual} 行的原文写成 {} 行", &m[1]));
            }
        }
    }
    let sides = s(item, "passage").split("____").collect::<Vec<_>>();
    if sides.len() != 2 {
        return reasons;
    }
    let neighbor = rx(
        r#"(空[前后])(?:面|边)?(?:紧跟(?:着)?|(?:紧接(?:着)?的)?(?:这|一|那)?句(?:话)?是|是)\s*[：“「"]?\s*([A-Za-z][A-Za-z’'“”" ,\-]*)"#,
    );
    for m in neighbor.captures_iter(part).flatten() {
        let side = usize::from(&m[1] != "空前");
        let quoted = tokens(&m[2]);
        let actual = tokens(sides[side]);
        let span = m.get(0).unwrap();
        if quoted.len() < 6
            || options::contains(sides[side], &quoted)
            || !options::asserts(part, span.start(), span.end())
        {
            continue;
        }
        let misplaced = items.as_object().into_iter().flatten().any(|(j, v)| {
            j != n
                && s(v, "passage")
                    .split("____")
                    .any(|p| options::contains(p, &quoted))
        });
        if misplaced
            || actual.len() >= 6
                && actual[..4] == quoted[..4]
                && actual[..actual.len().min(quoted.len()).min(9)] != quoted[..quoted.len().min(9)]
        {
            reasons.push(format!("{}所引英文与本卷实际紧邻横线的句子不符", &m[1]));
        }
    }
    if sides[0].to_lowercase().contains("not bringing a gift")
        && s(bank, l).starts_with("It is, in fact, the technically correct")
    {
        let pat = rx(
            r#"(?i)(?<![A-Za-z])(?:G(?:项|选项)?(?:的)?\s*|[Ii]t\s*|它)(?:把(?:送|带)?礼物(?:这件事)?(?:定性为|说成)|(?:所指|指(?:代)?(?:的)?(?:是|前面的)?|回指(?:的是)?)(?:前文|前面|前句)?(?:的)?(?:送礼|带礼物|送礼物))|(?<![A-Za-z])G(?:项|选项)?\s*(?:说|写的是)?\s*[“"]?Gifts\s*,?\s+in fact\s*,?\s+are\b"#,
        );
        if pat
            .find_iter(part)
            .flatten()
            .any(|m| options::asserts(part, m.start(), m.end()))
        {
            reasons.push("把 It 回指的不带礼物解释成送礼，或改写了印刷主语".into());
        }
    }
    reasons
}
pub fn conflicts(body: &str, summary: &str, items: &Value, reviewed: &Value) -> Result<Value> {
    let rows = segments::summary_items(summary, true, false, false)?
        .into_iter()
        .filter(|c| !c.1.is_empty())
        .collect::<Vec<_>>();
    let parts = sections(
        body,
        &reviewed
            .as_object()
            .into_iter()
            .flat_map(|m| m.keys())
            .cloned()
            .collect(),
    );
    let misquoted = options::misquotes(body, &rows, items);
    let mut result = json!({});
    for (n, v) in reviewed.as_object().into_iter().flatten() {
        let (l, why) = (v[0].as_str().unwrap_or(""), v[1].as_str().unwrap_or(""));
        let it = &items[n];
        let mut errors = vec![];
        if misquoted.iter().any(|i| i.0 == *n) {
            errors.push("正文引用与所选字母的印刷原文不符".into());
        }
        if !rows.iter().any(|c| &c.0 == n) {
            errors.push("汇总缺这个空".into());
        }
        for (_, picked, quote) in rows.iter().filter(|c| &c.0 == n) {
            if picked != l {
                errors.push(format!("汇总写 {picked}，本空应选 {l}"));
            }
            let q = tokens(quote);
            if !q.is_empty() && !options::contains(s(&it["options"], picked), &q) {
                errors.push(format!("{picked} 行没有所引的选项原文"));
            }
        }
        let ps = parts.get(n).map(Vec::as_slice).unwrap_or_default();
        let said: BTreeSet<_> = conclusions(ps, &["PICK"]).into_iter().collect();
        if said.iter().any(|p| p != l) {
            errors.push(format!(
                "正文定为 {}",
                said.into_iter().collect::<Vec<_>>().join("、")
            ));
        }
        for p in ps {
            errors.extend(printed_claims(p, n, it, items, l));
        }
        if !errors.is_empty() {
            let mut seen = HashSet::new();
            errors.retain(|s| seen.insert(s.clone()));
            result[n] =
                format!("{}。{l}. {} {why}", errors.join("、"), s(&it["options"], l)).into();
        }
    }
    Ok(result)
}
fn paragraphs<'a>(body: &'a str, numbers: &HashSet<String>) -> Vec<(Option<String>, &'a str)> {
    let mut owner = None;
    let mut out = vec![];
    let split = rx(r"\n+|(?<=[。！？，；,;])(?=\s*(?:再看|接着看|最后看)?第\s*\d+\s*[空题])");
    let heading = rx(
        r"(?:第\s*(\d{1,3})\s*(?:[空题]|(?=[、和与]\d))|(?:再看|先看|接着看|最后看|再答|^)(\d{1,3})\s*(?:[空题.。、：:]|先看|这里))",
    );
    for p in split
        .split(body.trim())
        .flatten()
        .filter(|p| !p.trim().is_empty())
    {
        let lead = p
            .trim()
            .split(['。', '！', '？'])
            .next()
            .unwrap_or("")
            .chars()
            .take(48)
            .collect::<String>();
        if yes(r"(?:第\s*)?\d+\s*(?:到|至|[-—])\s*\d+\s*[空题]", &lead) {
            owner = None
        } else if let Ok(Some(m)) = heading.captures(&lead) {
            owner = m.get(1).or(m.get(2)).map(|v| v.as_str().to_owned());
        }
        out.push((owner.clone(), p));
    }
    if numbers.len() == 1
        && out
            .iter()
            .all(|(n, _)| n.as_ref().is_none_or(|k| numbers.contains(k)))
    {
        for (n, _) in &mut out {
            *n = numbers.iter().next().cloned()
        }
    }
    out
}
fn corrected_summary(summary: &str, problems: &Value, items: &Value, reviewed: &Value) -> String {
    let marks = ITEM.captures_iter(summary).flatten().collect::<Vec<_>>();
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    let repaired = |n: &str| {
        let l = reviewed[n][0].as_str().unwrap_or("");
        format!("{n} {l} {}", s(&items[n]["options"], l))
    };
    for (i, m) in marks.iter().enumerate() {
        let n = &m[1];
        if problems.get(n).is_some() {
            if seen.insert(n.to_string()) {
                out.push(repaired(n));
            }
        } else {
            out.push(
                summary[m.get(0).unwrap().start()
                    ..marks
                        .get(i + 1)
                        .map_or(summary.len(), |c| c.get(0).unwrap().start())]
                    .trim_matches([' ', '，', ',', '；', ';'])
                    .to_owned(),
            );
        }
    }
    for n in number_keys(problems) {
        if !seen.contains(&n) {
            out.push(repaired(&n));
        }
    }
    out.join("，")
}
pub fn checked_draft(
    ctx: &Review,
    model: &mut impl Models,
    q: &Value,
    t: &Value,
    body: &str,
    summary: &str,
    facts: &Value,
) -> Result<(String, String)> {
    let items = &t["_gap_print"];
    let issues = conflicts(body, summary, items, facts)?;
    if !truthy(&issues) {
        return Ok((body.into(), summary.into()));
    }
    let nums = number_keys(&issues);
    let detail = issues
        .as_object()
        .unwrap()
        .iter()
        .map(|(n, v)| format!("第{n}空：{}", v.as_str().unwrap_or("")))
        .collect::<Vec<_>>()
        .join("；");
    ctx.event("WARN", &format!("七选五原卷定位复核：{detail}"))?;
    let mut revision = t.clone();
    revision["paper_review"] = detail.into();
    revision["targets"] = nums.join("、").into();
    let mut selected = json!({});
    let mut answers = json!({});
    for n in issues.as_object().unwrap().keys() {
        selected[n] = items[n].clone();
        answers[n] = facts[n].clone();
    }
    revision["_semantic_items"] = selected;
    revision["fixed_answers"] = answers.clone();
    let output = match model.answer(q, &mut revision, ctx.index, ctx.total) {
        Ok(s) => s,
        Err(err) => {
            ctx.event("WARN", &format!("七选五定向重答未完成（{err}）"))?;
            String::new()
        }
    };
    let (clean, _) = segments::split_unclear(&output);
    let (draft, key) = segments::split_summary(&clean);
    let key = followup::summary(q, &revision, draft, key);
    let still = conflicts(draft, &key, items, &answers)?;
    let known = nums.iter().cloned().collect::<HashSet<_>>();
    let mut fresh = HashMap::<String, Vec<&str>>::new();
    for (n, p) in paragraphs(draft, &known) {
        if let Some(n) = n.filter(|n| known.contains(n) && still.get(n).is_none()) {
            fresh.entry(n).or_default().push(p);
        }
    }
    let mut fixed = HashMap::new();
    for n in &nums {
        let it = &items[n];
        let rule = &facts[n];
        let l = rule[0].as_str().unwrap_or("");
        let why = rule[1].as_str().unwrap_or("");
        let text = if let Some(p) = fresh.get(n) {
            p.join("\n\n")
        } else {
            let (a, b) = s(it, "passage")
                .split_once("____")
                .ok_or("经核对的七选五原句缺少空号")?;
            let a = a.trim();
            let b = b.trim();
            let mut place = if a.is_empty() {
                "这空在段首。".into()
            } else {
                format!("空前写的是 {a}")
            };
            if !b.is_empty() {
                place.push_str(&format!(" 空后紧跟 {b}"));
            }
            format!(
                "第{n}空选 {l}。{place}\n\n{l}. {} {why}",
                s(&it["options"], l)
            )
        };
        fixed.insert(n.clone(), text);
    }
    let mut old = ITEM
        .captures_iter(summary)
        .flatten()
        .map(|m| m[1].to_string())
        .collect::<HashSet<_>>();
    if old.is_empty() {
        old.extend(
            facts
                .as_object()
                .into_iter()
                .flat_map(|v| v.keys().cloned()),
        );
    }
    let mut parts = vec![];
    let mut done = HashSet::new();
    for (n, p) in paragraphs(body, &old) {
        if let Some(n) = n.as_ref().filter(|n| fixed.contains_key(*n)) {
            if done.insert(n.clone()) {
                parts.push(fixed[n].clone());
            }
        } else if n.is_some() || !yes(r"(?<![A-Za-z])[A-G](?![A-Za-z])", p) {
            parts.push(p.into());
        }
    }
    for n in &nums {
        if !done.contains(n) {
            parts.push(fixed[n].clone());
        }
    }
    let kept = nums
        .iter()
        .filter(|n| !fresh.contains_key(*n))
        .cloned()
        .collect::<Vec<_>>();
    if !kept.is_empty() {
        ctx.event(
            "INFO",
            &format!("定向重答后采用本卷已核讲解：第{}空", kept.join("、")),
        )?;
    }
    Ok((
        parts.join("\n\n"),
        corrected_summary(summary, &issues, items, facts),
    ))
}
