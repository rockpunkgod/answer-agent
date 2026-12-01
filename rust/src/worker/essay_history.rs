//! Look up only this student's own prompts, manuscripts and already delivered feedback.
use super::{WorkResult, items, s, writing};
use crate::{
    config::truthy,
    cursor::writing_followup::{delivered_essay, recent_questions, saved_units},
    store::rows,
};
use answer_vision::writing::{KINDS, same};
use chrono::{DateTime, Local, SecondsFormat, TimeDelta};
use regex::Regex;
use rusqlite::{Connection, params, params_from_iter, types::Value as SqlValue};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;
static NAMED: LazyLock<Regex> = LazyLock::new(|| Regex::new("续写|应用文|另一篇|作文").unwrap());
static PROMPT_ONLY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:老师[，,：: ]*)?(?:(?:这|那)(?:个|张)?(?:是|就是)|补发|补充|补上)?(?:刚才|刚刚|之前|前面)?(?:那[道篇张])?(?:作文|续写|应用文)?的?(?:原题|原文|题面|题目)(?:照片|图片)?[。！!，, ]*$").unwrap()
});

pub fn pending_from_history(
    db: &Connection,
    row: &Value,
    question: &Value,
    now: DateTime<Local>,
) -> WorkResult<Vec<Value>> {
    let words = writing::words(question);
    if writing::current_photos(question)
        .into_iter()
        .any(same::source_photo)
        || !NAMED.is_match(&words)
    {
        return Ok(Vec::new());
    }
    let since = (now - TimeDelta::hours(24)).to_rfc3339_opts(SecondsFormat::Secs, false);
    let previous = rows(
        db,
        "SELECT id,context_plan FROM questions WHERE group_name=? AND student=? AND id<? AND status='SENT' AND created_at>=? ORDER BY id DESC",
        params![
            s(&row["group_name"]),
            s(&row["student"]),
            row["id"].as_i64(),
            since
        ],
    )?;
    let named: Vec<_> = KINDS
        .into_iter()
        .filter(|k| words.contains(&k.replace("读后续写", "续写")))
        .collect();
    for p in previous {
        let original = saved_units(&p);
        if original.is_empty() {
            continue;
        }
        let mut units: Vec<_> = original
            .into_iter()
            .filter(|u| {
                u["status"] == "pending" && (named.is_empty() || named.contains(&s(&u["kind"])))
            })
            .collect();
        for u in &mut units {
            u.as_object_mut().unwrap().shift_remove("delivery_end");
        }
        return Ok(units);
    }
    Ok(Vec::new())
}
fn text_of(db: &Connection, row: &Value, refs: &Value) -> WorkResult<String> {
    let ids = items(refs)
        .iter()
        .filter_map(|r| r[0].as_i64())
        .collect::<Vec<_>>();
    if ids.is_empty() {
        return Ok(String::new());
    }
    let sql = format!(
        "SELECT m.id,m.text FROM messages m JOIN questions q ON q.id=m.question_id WHERE q.group_name=? AND q.student=? AND q.id<=? AND m.id IN ({})",
        vec!["?"; ids.len()].join(",")
    );
    let mut args = vec![
        SqlValue::Text(s(&row["group_name"]).to_owned()),
        SqlValue::Text(s(&row["student"]).to_owned()),
        SqlValue::Integer(row["id"].as_i64().unwrap_or_default()),
    ];
    args.extend(ids.iter().copied().map(SqlValue::Integer));
    let texts = rows(db, &sql, params_from_iter(args))?
        .into_iter()
        .filter_map(|r| Some((r["id"].as_i64()?, s(&r["text"]).to_owned())))
        .collect::<HashMap<_, _>>();
    Ok(ids
        .iter()
        .map(|n| texts.get(n).map(String::as_str))
        .collect::<Option<Vec<_>>>()
        .map(|v| v.join(" "))
        .unwrap_or_default())
}
fn prompt_in_catalog<'a, F: FnMut(&str, &str, &str) -> bool>(
    unit: &Value,
    catalog: &[&'a Value],
    essay: &str,
    check: &mut F,
) -> Option<&'a Value> {
    let kind = s(&unit["kind"]);
    if !KINDS.contains(&kind) || essay.trim().is_empty() {
        return None;
    }
    let own: HashSet<_> = items(&unit["source_draft"])
        .iter()
        .filter_map(|r| r[0].as_i64())
        .collect();
    let found = catalog
        .iter()
        .copied()
        .rev()
        .filter(|p| {
            !p["id"].as_i64().is_some_and(|n| own.contains(&n))
                && same::prompt_mark(kind, s(&p["text"]))
        })
        .take(8)
        .filter(|p| same::source_photo(p) && check(kind, s(&p["text"]), essay))
        .collect::<Vec<_>>();
    match found.as_slice() {
        [one] => Some(*one),
        _ => None,
    }
}
pub fn pair_across<F>(
    db: &Connection,
    row: &Value,
    question: &Value,
    units: &[Value],
    mut local: F,
) -> WorkResult<Vec<Value>>
where
    F: FnMut(&str, &str) -> Option<bool>,
{
    let half = |u: &Value| truthy(&u["source_prompt"]) != truthy(&u["source_draft"]);
    if !units.iter().any(half) {
        return Ok(units.to_vec());
    }
    let recent = recent_questions(db, row)?;
    let owners: HashSet<_> = recent
        .iter()
        .chain([row])
        .filter_map(|r| r["id"].as_i64())
        .collect();
    let catalog = items(&question["image_catalog"])
        .iter()
        .filter(|p| {
            p["question_id"]
                .as_i64()
                .is_some_and(|id| owners.contains(&id))
        })
        .collect::<Vec<_>>();
    let earlier = recent
        .iter()
        .filter(|q| {
            matches!(
                s(&q["status"]),
                "SENT" | "SENDING" | "ANSWERED" | "HUMAN" | "SKIPPED"
            )
        })
        .flat_map(saved_units)
        .collect::<Vec<_>>();
    let mut check = |kind: &str, prompt: &str, draft: &str| {
        same::same_essay(kind, prompt, draft)
            .or_else(|| local(prompt, draft))
            .unwrap_or(false)
    };
    let mut taken = HashSet::new();
    let mut out = Vec::new();
    for u in units {
        if !half(u) {
            out.push(u.clone());
            continue;
        }
        let (have, need) = if truthy(&u["source_prompt"]) {
            ("source_prompt", "source_draft")
        } else {
            ("source_draft", "source_prompt")
        };
        let kind = s(&u["kind"]);
        let mut matches = HashMap::new();
        for e in &earlier {
            let key = e[need].to_string();
            if e["kind"] != u["kind"]
                || !truthy(&e[need])
                || truthy(&e[have])
                || taken.contains(&key)
            {
                continue;
            }
            let orig = text_of(db, row, &u[have])?;
            let prior = text_of(db, row, &e[need])?;
            let (prompt, essay) = if have == "source_prompt" {
                (&orig, &prior)
            } else {
                (&prior, &orig)
            };
            if check(kind, prompt, essay) {
                matches.entry(key).or_insert(e);
            }
        }
        if matches.len() > 1 {
            out.push(u.clone());
            continue;
        }
        let mut joined = u.clone();
        joined["status"] = "pending".into();
        if let Some((key, e)) = matches.into_iter().next() {
            taken.insert(key);
            joined[need] = e[need].clone();
            if need == "source_draft" {
                joined["first"] = e["first"].clone();
                joined["last"] = e["last"].clone()
            }
            joined["label"] = [&u["label"], &e["label"]]
                .into_iter()
                .find(|v| truthy(v) && !s(v).contains("未标题"))
                .cloned()
                .unwrap_or_else(|| {
                    if truthy(&u["label"]) {
                        u["label"].clone()
                    } else {
                        e["label"].clone()
                    }
                });
            joined["paired_from"] = json!({"question":e["origin"],"unit":e["unit"]});
            if let Some(delivered) = delivered_essay(db, row, e)? {
                joined["paired_from"]["delivered"] = delivered
            }
        } else {
            let source = text_of(db, row, &u[have])?;
            let page = if need == "source_prompt" {
                prompt_in_catalog(u, &catalog, &source, &mut check)
            } else {
                let excluded: HashSet<_> = items(&u[have])
                    .iter()
                    .chain(
                        earlier
                            .iter()
                            .filter(|e| e["kind"] == u["kind"])
                            .flat_map(|e| items(&e["source_draft"])),
                    )
                    .filter_map(|r| r[0].as_i64())
                    .collect();
                let candidates = catalog
                    .iter()
                    .copied()
                    .rev()
                    .filter(|p| !p["id"].as_i64().is_some_and(|n| excluded.contains(&n)))
                    .take(8)
                    .filter(|p| {
                        same::draft_evidence(kind, &source, p)
                            && check(kind, &source, s(&p["text"]))
                    })
                    .collect::<Vec<_>>();
                if candidates.len() == 1 {
                    Some(candidates[0])
                } else {
                    None
                }
            };
            let Some(p) = page else {
                out.push(u.clone());
                continue;
            };
            let location = if need == "source_prompt" {
                "题面"
            } else {
                "习作正文"
            };
            joined[need] = json!([[p["id"], format!("原照片里与本题对应的{kind}{location}")]]);
            joined["paired_from"] = json!({"question":p["question_id"],"photo":p["id"]});
        }
        out.push(joined)
    }
    Ok(out)
}
pub fn supplementary_tasks(question: &Value, tasks: &[Value], units: &[Value]) -> Vec<Value> {
    let pages: HashSet<_> = units
        .iter()
        .filter(|u| truthy(&u["paired_from"]["delivered"]))
        .flat_map(|u| items(&u["prompt"]))
        .filter_map(|r| r[0].as_i64())
        .collect();
    if pages.is_empty() {
        return tasks.to_vec();
    }
    let words = writing::words(question);
    if (!words.trim().is_empty() && !PROMPT_ONLY.is_match(words.trim()))
        || (words.trim().is_empty()
            && items(&question["parts"])
                .iter()
                .any(|p| p["kind"] == "image" && p["role"] != "context"))
    {
        return tasks.to_vec();
    }
    tasks
        .iter()
        .filter(|t| {
            items(&t["images"]).is_empty()
                || items(&t["images"])
                    .iter()
                    .any(|p| p.as_i64().is_none_or(|id| !pages.contains(&id)))
        })
        .cloned()
        .collect()
}
