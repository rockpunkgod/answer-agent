//! Limit a follow-up summary to the current paper after confirming every removed choice was delivered.
use super::*;
use crate::{
    config::truthy,
    intake_text::question_numbers,
    service::question_review::summary::{conclusions, sections},
};
use std::collections::HashSet;

/// A quoted single-item follow-up may reason through a distractor and leave the
/// positive choice only in the private summary. Use an independent reading of
/// the actual option bank before adding the missing conclusion to the message.
pub fn finish_reading_choice(t: &Value, body: &str, summary: &str) -> String {
    if t["type"] != "阅读理解" || !truthy(&t["quoted_reading"]) || body.trim().is_empty() {
        return body.into();
    }
    let targets = evidence::missing_targets(s(t, "targets"), "");
    let [n] = targets.as_slice() else { return body.into() };
    let choices = crate::segments::summary_items(summary, true, false, false).unwrap_or_default();
    let [(number, letter, _)] = choices.as_slice() else { return body.into() };
    if number != n || !matches!(letter.as_str(), "A" | "B" | "C" | "D")
        || t["_independent_reading"][n].as_str() != Some(letter.as_str())
    {
        return body.into();
    }
    let item = &t["_semantic_items"][n];
    let option = s(&item["options"], letter).trim();
    let cited = rx(r"[A-Za-z]+(?:['’][A-Za-z]+)?(?:\s+[A-Za-z]+(?:['’][A-Za-z]+)?){3,}")
        .find_iter(body).flatten()
        .filter(|quote| !evidence::supporting_quote(item, quote.as_str()).is_empty())
        .map(|quote|quote.range()).collect::<Vec<_>>();
    let mentions_choice = rx(&format!(r"(?<![A-Za-z]){letter}(?![A-Za-z])")).find_iter(body).flatten().any(|m| {
        let printed_article = letter == "A" && yes(r"^\s+[a-z]", &body[m.end()..])
            && cited.iter().any(|span| span.contains(&m.start()) && m.end() < span.end);
        !printed_article
    });
    if option.is_empty()
        || cited.is_empty() || mentions_choice
        || yes("待定|无法确定|无法判断|不能确定|不能判断|暂时[不未]能|看不清", body)
        || !conclusions(&[body.to_owned()], &["PICK", "INFERRED", "ACCEPTED"]).is_empty()
    {
        return body.into();
    }
    format!("{}\n\n所以第{n}题选 {letter}，{}。", body.trim_end(), option.trim_end_matches(['.', '。']))
}

pub fn summary(q: &Value, t: &Value, body: &str, summary: &str) -> String {
    if truthy(&t["quoted_rule"]) {
        return "无".into();
    }
    let keep = || summary.to_owned();
    if !truthy(&t["quoted_reading"])
        || t["type"] != "阅读理解"
        || summary.is_empty()
        || matches!(
            s(&q["context_plan"], "scope"),
            "all_batch" | "remaining_batch"
        )
    {
        return keep();
    }
    let wanted = evidence::missing_targets(s(t, "targets"), "")
        .into_iter()
        .collect::<HashSet<_>>();
    if wanted.is_empty() || !wanted.iter().all(|n| n.bytes().all(|c| c.is_ascii_digit())) {
        return keep();
    }
    let delimiter = rx(r"\s*[,，；;\n]+\s*(?=(?:第\s*)?\d{1,3}(?!\d))");
    let rows = delimiter
        .split(summary.trim())
        .collect::<std::result::Result<Vec<_>, _>>()
        .unwrap_or_default();
    let row =
        rx(r"^(?:第\s*)?(\d{1,3})\s*(?:题)?\s*[:：]?\s*([A-G])(?![A-Za-z])\s*[.．]?\s*(.*)\z");
    let Some(matches) = rows
        .iter()
        .map(|s| row.captures(s).ok().flatten())
        .collect::<Option<Vec<_>>>()
    else {
        return keep();
    };
    let nums = matches
        .iter()
        .map(|m| m[1].to_owned())
        .collect::<HashSet<_>>();
    if nums.len() != rows.len() || !wanted.is_subset(&nums) || nums == wanted {
        return keep();
    }
    let Some(old) = list(&q["history"]).iter().find(|h| {
        h["id"] == t["quoted_reading"] && truthy(&h["delivered"]) && truthy(&h["answer"])
    }) else {
        return keep();
    };
    let (Ok(plan), Ok(context)) = (
        serde_json::from_str::<Value>(s(old, "plan")),
        serde_json::from_str::<Value>(s(old, "context_plan")),
    ) else {
        return keep();
    };
    let [previous] = list(&plan) else {
        return keep();
    };
    let catalog = list(&context["catalog_ids"]);
    let images = list(&previous["images"]);
    let selected = set(&t["images"]);
    let photos = list(&q["image_catalog"])
        .iter()
        .filter(|p| {
            p["image_number"]
                .as_i64()
                .is_some_and(|n| selected.contains(&n))
        })
        .collect::<Vec<_>>();
    if photos.is_empty() || images.is_empty() {
        return keep();
    }
    let Some(source) = images
        .iter()
        .map(|i| catalog.get(i.as_u64()?.checked_sub(1)? as usize)?.as_i64())
        .collect::<Option<BTreeSet<_>>>()
    else {
        return keep();
    };
    if Some(source)
        != photos
            .iter()
            .map(|p| p["id"].as_i64())
            .collect::<Option<BTreeSet<_>>>()
    {
        return keep();
    }
    let sheet = evidence::reading_transcript(&photos, &BTreeSet::new(), false);
    let delivered = sections(s(old, "answer"), &nums);
    let discussed = question_numbers(body).unwrap_or_default();
    let mut kept = Vec::new();
    for (raw, m) in rows.iter().zip(matches) {
        let (n, l, phrase) = (&m[1], &m[2], &m[3]);
        let parts = delivered.get(n).map(Vec::as_slice).unwrap_or_default();
        let mut choices = conclusions(parts, &["PICK"]);
        if choices.is_empty() {
            choices = conclusions(parts, &["ACCEPTED", "INFERRED"])
        }
        if wanted.contains(n)
            || n.parse::<u32>().is_ok_and(|i| discussed.contains(&i))
            || yes(&format!(r"(?<!\d){n}(?!\d)"), body)
            || choices.is_empty()
            || choices.iter().any(|v| v != l)
        {
            kept.push(*raw);
            continue;
        }
        let opts = sheet
            .map(|v| s(&v["questions"][n]["options"], l))
            .unwrap_or_default();
        let qwords = words(r"[a-z]+|\d+", &phrase.to_lowercase());
        let matched = if phrase.trim().is_empty() {
            true
        } else if qwords.is_empty() || yes(r"[\u3400-\u9fff]", phrase) {
            false
        } else if !opts.is_empty() {
            qwords == words(r"[a-z]+|\d+", &opts.to_lowercase())
        } else {
            let suffix = qwords.join(r"[^\w\u3400-\u9fff]+");
            let pat =
                format!(r"(?<![A-Za-z]){l}\s*[.．]?\s*(?i:{suffix})(?=\s*(?:[，。；;!?！？]|\z))");
            parts.iter().any(|p| yes(&pat, p))
        };
        if !matched {
            kept.push(*raw)
        }
    }
    if kept.len() == rows.len() {
        keep()
    } else {
        kept.join("；")
    }
}
