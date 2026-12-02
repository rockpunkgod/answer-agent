//! Restrict a grammar rewrite to the blank whose photographed boundaries contradicted the draft.
use super::*;
use crate::{config::truthy, intake_text::question_numbers, segments};
use serde_json::json;
use std::collections::HashSet;
mod anchors;
mod scope;
#[cfg(feature = "native-ocr")]
mod wrong_batch;
#[cfg(feature = "native-ocr")]
pub use wrong_batch::restore_wrong_batch;
pub use anchors::{conflicts, paragraphs, quotes};
pub use scope::{explanation_guidance, repair_explanation};
fn answers(summary: &str) -> Result<Value> {
    let mut map = json!({});
    for (n, _, fill) in segments::summary_items(summary, false, true, false)? {
        map[n] = fill.into();
    }
    Ok(map)
}
fn entries(v: &Value) -> impl Iterator<Item = (&String, &Value)> {
    v.as_object().into_iter().flatten()
}
fn labels(v: &Value) -> HashSet<String> {
    entries(v).map(|(n, _)| n.clone()).collect()
}
fn ordered(nums: &HashSet<String>) -> String {
    let mut v = nums.iter().cloned().collect::<Vec<_>>();
    v.sort_by_key(|n| n.parse::<u32>().unwrap_or(u32::MAX));
    v.join("、")
}
pub fn check(
    ctx: &Review,
    model: &mut impl Models,
    q: &Value,
    t: &mut Value,
    body: &str,
    summary: &str,
    bounds: &Value,
    unclear: &[String],
) -> Result<(String, String)> {
    let mut marked = unclear.iter().cloned().collect::<HashSet<_>>();
    for (n, _, fill) in segments::summary_items(summary, false, false, false)? {
        if fill != "待定" {
            marked.remove(&n);
        }
    }
    let issues = conflicts(body, summary, bounds, &marked)?;
    if !truthy(&issues) {
        return Ok((body.into(), summary.into()));
    }
    let nums = labels(&issues);
    let detail = entries(&issues)
        .filter_map(|(_, v)| v.as_str())
        .collect::<Vec<_>>()
        .join("；");
    ctx.event("WARN", &format!("语法填空原卷复核：{detail}"))?;
    let mut old = answers(summary)?;
    let mut sections = paragraphs(body);
    let old_rows = segments::summary_items(summary, false, true, false)?;
    if sections.is_empty()
        && let [(n, _, _)] = old_rows.as_slice()
        && let Ok(id) = n.parse::<u32>()
        && question_numbers(s(t, "targets")).unwrap_or_default() == BTreeSet::from([id])
    {
        sections.insert(n.clone(), body.into());
    }
    let mut replacements = Vec::new();
    for (n, _) in entries(&issues) {
        let Some(reviewed) = anchors::reviewed(n, &bounds[n]) else {
            break;
        };
        let Some(part) = sections.get(n) else { break };
        if truthy(&reviewed["example"])
            || matches!(s(&old, n), "" | "待定")
            || part.is_empty()
            || body.matches(part).count() != 1
        {
            break;
        }
        replacements.push((n, part, reviewed));
    }
    if replacements.len() == nums.len() && old.as_object().unwrap().len() == old_rows.len() {
        let mut after = body.to_owned();
        for (n, part, r) in replacements {
            after = after.replacen(part, s(r, "body"), 1);
            old[n] = r["fill"].clone();
        }
        return Ok((
            after,
            entries(&old)
                .map(|(n, w)| format!("{n} {}", w.as_str().unwrap_or("")))
                .collect::<Vec<_>>()
                .join("，"),
        ));
    }
    let stable = labels(&old)
        .difference(&nums)
        .cloned()
        .collect::<HashSet<_>>();
    let separate = stable.iter().all(|n| sections.contains_key(n));
    let mut correction = t.clone();
    if separate {
        correction["targets"] = ordered(&nums).into();
    }
    correction["paper_review"] = detail.into();
    if !correction["recovered"].is_object() {
        correction["recovered"] = json!({});
    }
    for (n, a) in entries(bounds).filter(|(n, _)| nums.contains(*n)) {
        correction["recovered"][n] = json!({"sentence":anchors::sentences(n,a),"hint":a["hint"]});
    }
    let text = match model.answer(q, &mut correction, ctx.index, ctx.total) {
        Ok(s) => s,
        Err(e) => {
            ctx.event("WARN", &format!("这几个语法空的定向重答未完成（{e}）"))?;
            String::new()
        }
    };
    let (clean, hidden) = segments::split_unclear(&text);
    let (draft, closing) = segments::split_summary(&clean);
    let new = answers(closing)?;
    let mut revised = paragraphs(draft);
    if new.as_object().unwrap().len() == 1 && !draft.is_empty() {
        let n = new.as_object().unwrap().keys().next().unwrap();
        revised.entry(n.clone()).or_insert_with(|| draft.into());
    }
    let failures = labels(&conflicts(
        draft,
        closing,
        bounds,
        &hidden.into_iter().collect(),
    )?);
    let unresolved = nums
        .iter()
        .filter(|&n| {
            draft.is_empty()
                || new.get(n).and_then(Value::as_str).unwrap_or("待定") == "待定"
                || failures.contains(n)
        })
        .cloned()
        .collect::<HashSet<_>>();
    if unresolved.is_empty()
        && labels(&new) == labels(&old).union(&nums).cloned().collect()
        && failures.is_empty()
        && (!separate || stable.is_empty())
        && stable.iter().all(|n| new[n] == old[n])
    {
        return Ok((draft.into(), closing.into()));
    }
    let mut sequence = entries(&old).map(|(n, _)| n.clone()).collect::<Vec<_>>();
    sequence.extend(
        entries(&issues)
            .filter(|(n, _)| old.get(*n).is_none())
            .map(|(n, _)| n.clone()),
    );
    let mut missing = HashSet::new();
    let mut restored = HashSet::new();
    let mut body_out = Vec::new();
    let mut key_out = Vec::new();
    for n in sequence {
        let mut value = old.get(&n).and_then(Value::as_str).unwrap_or("").to_owned();
        let mut text = sections.get(&n).cloned().unwrap_or_default();
        if nums.contains(&n) && !unresolved.contains(&n) {
            value = s(&new, &n).into();
            text = revised.get(&n).cloned().unwrap_or_default();
        }
        if nums.contains(&n)
            && (unresolved.contains(&n) || text.is_empty())
            && truthy(&bounds[&n]["verified"])
        {
            if let Some(r) = anchors::reviewed(&n, &bounds[&n]) {
                value = s(r, "fill").into();
                if truthy(&r["example"]) {
                    value.push_str("（可行示例）");
                }
                text = s(r, "body").into();
                restored.insert(n.clone());
            } else {
                value = "待定".into();
                text.clear();
            }
        }
        if text.is_empty()
            && !unresolved.contains(&n)
            && !failures.contains(&n)
            && s(&new, &n) == value
        {
            text = revised.get(&n).cloned().unwrap_or_default();
        }
        if text.is_empty() {
            if value.is_empty() || value == "待定" {
                value = "待定".into();
                text = format!("第{n}空的填法还需核对。");
            } else {
                text = format!("第{n}空填 {value}。");
            }
            missing.insert(n.clone());
        }
        key_out.push(format!("{n} {value}"));
        body_out.push(text);
    }
    if !restored.is_empty() {
        ctx.event(
            "INFO",
            &format!("定向重答后采用本卷已核讲解：{}", ordered(&restored)),
        )?;
    }
    missing.extend(unresolved.difference(&restored).cloned());
    if !missing.is_empty() {
        let msg = format!("语法原卷定向复核仍待处理：{}", ordered(&missing));
        ctx.event("WARN", &msg)?;
        t["_grammar_pending"] = msg.into();
    }
    Ok((body_out.join("\n\n"), key_out.join("，")))
}
