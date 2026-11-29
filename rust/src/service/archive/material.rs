use super::*;
use std::collections::BTreeSet;
fn encoded(v: &Value, k: &str, default: Value) -> Value {
    s(v, k).parse::<Value>().unwrap_or(default)
}
pub fn collect(
    db: &Connection,
    after: i64,
    archived: Option<&BTreeSet<i64>>,
    max: usize,
) -> Result<Vec<Value>, String> {
    let records = if archived.is_some() {
        rows(
            db,
            "SELECT * FROM questions WHERE status IN ('SENT','HUMAN') ORDER BY id",
            [],
        )
    } else {
        rows(
            db,
            "SELECT * FROM questions WHERE id>? AND status IN ('SENT','HUMAN') ORDER BY id LIMIT ?",
            params![after, max as i64],
        )
    }
    .map_err(err)?;
    let mut entries = vec![];
    for r in records
        .into_iter()
        .filter(|r| !archived.is_some_and(|d| d.contains(&id(r))))
        .take(max)
    {
        if r["kind"] == "请先批改" {
            continue;
        }
        let parts = rows(
            db,
            "SELECT id,kind,text,image_path,role FROM messages WHERE question_id=? ORDER BY id",
            [id(&r)],
        )
        .map_err(err)?;
        let plan = encoded(&r, "plan", json!([]));
        let search = encoded(&r, "search_result", json!({}));
        let mut originals = vec![];
        let mut cleans = vec![];
        for record in list(&search, "images") {
            let matched: BTreeSet<_> = list(record, "matches")
                .iter()
                .filter_map(|m| m["candidate_id"].as_str())
                .collect();
            for c in list(record, "candidates")
                .iter()
                .chain(list(record, "bank_candidates"))
            {
                if matched.contains(s(c, "hint_id")) && !s(c, "text").is_empty() {
                    originals.push(s(c, "text"))
                }
            }
            let erase = &record["handwriting_erase"];
            if erase["status"] == "CLEANED" && !s(erase, "text").is_empty() {
                cleans.push(s(erase, "text"))
            }
        }
        let mut texts: Vec<String> = parts
            .iter()
            .filter(|p| p["kind"] == "image" && !s(p, "text").is_empty())
            .map(|p| s(p, "text").into())
            .collect();
        let (mut source, mut original) = if !originals.is_empty() {
            ("作业帮原题", originals.join("\n\n"))
        } else if !cleans.is_empty() {
            ("去手写后识别", cleans.join("\n\n"))
        } else {
            ("照片识别", texts.join("\n\n"))
        };
        if texts.is_empty() {
            let ctx = encoded(&r, "context_plan", json!({}));
            let cat = list(&ctx, "catalog_ids");
            let indices: BTreeSet<_> = plan
                .as_array()
                .into_iter()
                .flatten()
                .flat_map(|t| list(t, "images"))
                .filter_map(Value::as_i64)
                .collect();
            let used: Vec<_> = indices
                .into_iter()
                .filter(|n| *n > 0)
                .filter_map(|n| cat.get((n - 1) as usize))
                .collect();
            let used = if used.is_empty() {
                cat.iter().collect()
            } else {
                used
            };
            for mid in used.into_iter().filter_map(Value::as_i64) {
                if let Some(text) = rows(
                    db,
                    "SELECT text FROM messages WHERE id=? AND kind='image'",
                    [mid],
                )
                .map_err(err)?
                .first()
                .and_then(|m| m["text"].as_str())
                .filter(|s| !s.is_empty())
                {
                    texts.push(text.to_owned())
                }
            }
            if texts.is_empty() {
                for prior in rows(db,"SELECT id FROM questions WHERE group_name=? AND student=? AND id<? ORDER BY id DESC LIMIT 5",params![s(&r,"group_name"),s(&r,"student"),id(&r)]).map_err(err)?{
                texts=rows(db,"SELECT text FROM messages WHERE question_id=? AND kind='image' AND text<>'' ORDER BY id",[id(&prior)]).map_err(err)?.iter().map(|m|s(m,"text").into()).collect();
                if !texts.is_empty(){break}
            }
            }
            if original.trim().is_empty() && !texts.is_empty() {
                source = "此前发的题图";
                original = texts.join("\n\n")
            }
        }
        let grading = encoded(&r, "grading", json!({}));
        let mut wrong = vec![];
        for im in list(&grading, "images")
            .iter()
            .filter(|p| p["status"] == "GRADED")
        {
            for m in list(im, "materials") {
                for i in list(m, "items").iter().filter(|i| i["mark"] == "错") {
                    let mut obj = json!({"image":im["image"],"material":m["material"]});
                    if let Some(vals) = i.as_object() {
                        obj.as_object_mut().unwrap().extend(vals.clone());
                    }
                    wrong.push(obj)
                }
            }
        }
        let asked: Vec<_> = parts
            .iter()
            .filter(|p| {
                p["kind"] == "text"
                    && !s(p, "text").is_empty()
                    && !matches!(s(p, "role"), "context" | "record")
            })
            .map(|p| s(p, "text"))
            .collect();
        let images: Vec<_> = parts
            .iter()
            .filter(|p| p["kind"] == "image" && !s(p, "image_path").is_empty())
            .map(|p| s(p, "image_path"))
            .collect();
        entries.push(json!({"id":r["id"],"group":r["group_name"],"student":r["student"],"kind":or(s(&r,"kind"),"其他"),"targets":s(&r,"targets"),"created_at":s(&r,"created_at"),"sent_at":s(&r,"sent_at"),"status":r["status"],"asked":asked,"images":images,"plan":plan,"summary":s(&r,"summary"),"answer":s(&r,"answer"),"original_source":source,"original":original,"wrong":wrong,"problem_text":texts.join("\n\n")}));
    }
    Ok(entries)
}
fn labels(v: &Value, k: &str, n: usize) -> Vec<String> {
    list(v, k)
        .iter()
        .filter_map(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .take(n)
        .map(str::to_owned)
        .collect()
}
fn bare(s: &str) -> String {
    s.chars().filter(|c| !c.is_whitespace()).collect()
}
pub fn pain(e: &Value, model: &mut Model<'_>) -> Value {
    let asked = strings(e, "asked");
    let focuses = list(e, "plan")
        .iter()
        .map(|t| s(t, "focus"))
        .filter(|t| !t.is_empty())
        .collect::<Vec<_>>();
    let wrong = list(e, "wrong")
        .iter()
        .map(|i| {
            format!(
                "图{} {} 第{}题",
                display(&i["image"]),
                s(i, "material"),
                display(&i["number"])
            )
        })
        .collect::<Vec<_>>();
    let input = format!(
        "学生原话：{}\n讲解计划的疑问：{}\n看图判出的错题：{}\n老师讲解（节选）：{}",
        asked.join(" / "),
        focuses.join("；"),
        wrong.join("；"),
        limit(s(e, "answer"), 2500)
    );
    let result = model("pain_points", id(e), s(&SPEC, "PAIN_PROMPT"), &input);
    let Ok(v) = result else {
        return json!({"pain_point":limit(&asked.join(" / "),200),"knowledge_points":[],"error_types":[],"advice":""});
    };
    let quote = s(&v, "evidence_quote").trim();
    let clean = bare(quote);
    let valid = !clean.is_empty()
        && quote.chars().count() <= 80
        && asked.iter().any(|s| bare(s).contains(&clean));
    json!({"pain_point":s(&v,"pain_point"),"evidence_quote":if valid{quote}else{""},"knowledge_points":labels(&v,"knowledge_points",6),"error_types":labels(&v,"error_types",4),"advice":s(&v,"advice")})
}
pub fn problem_key(e: &Value) -> String {
    let t = or(s(e, "problem_text"), s(e, "original"));
    let letters = t
        .to_lowercase()
        .replace('ß', "ss")
        .chars()
        .filter(char::is_ascii_lowercase)
        .take(800)
        .collect::<String>();
    if letters.len() >= 80 {
        format!("text:{letters}")
    } else {
        format!(
            "ask:{}",
            strings(e, "asked")
                .join(" ")
                .to_lowercase()
                .replace('ß', "ss")
                .chars()
                .filter(|c| c.is_alphanumeric() || *c == '_')
                .take(300)
                .collect::<String>()
        )
    }
}
pub fn duplicate(items: &[Value], key: &str) -> Option<usize> {
    let (kind, body) = key.split_once(':')?;
    if body.chars().count() < 20 {
        return None;
    }
    let mut found = None;
    let mut best = 0.;
    let threshold = if kind == "text" { 0.8 } else { 0.9 };
    let chars = body.chars().count();
    let mut histogram = std::collections::HashMap::new();
    for c in body.chars() {
        *histogram.entry(c).or_insert(0usize) += 1;
    }
    for (n, item) in items.iter().enumerate() {
        let Some((k, o)) = s(item, "key").split_once(':') else {
            continue;
        };
        if k != kind {
            continue;
        }
        let count = o.chars().count();
        if 2. * (chars.min(count) as f64) < 0.8 * (chars + count) as f64 {
            continue;
        }
        let mut remaining = histogram.clone();
        let matched = o
            .chars()
            .filter(|c| {
                remaining.get_mut(c).is_some_and(|v| {
                    if *v > 0 {
                        *v -= 1;
                        true
                    } else {
                        false
                    }
                })
            })
            .count();
        if 2. * (matched as f64) < 0.8 * (chars + count) as f64 {
            continue;
        }
        let ratio = crate::cursor::fingerprint::sequence_ratio(body, o, false);
        if ratio > best {
            best = ratio;
            found = Some(n)
        }
    }
    found.filter(|_| best >= threshold)
}
pub fn groups(
    model: &mut Model<'_>,
    purpose: &str,
    q: i64,
    prompt: &str,
    lines: &[String],
    ids: &[i64],
) -> Option<Vec<Value>> {
    let raw = model(purpose, q, s(&SPEC, prompt), &lines.join("\n")).ok()?;
    let mut seen = vec![];
    let mut vals = vec![];
    for g in list(&raw, "groups") {
        let members: Vec<_> = list(g, "ids")
            .iter()
            .filter_map(|i| {
                i.as_i64()
                    .or_else(|| i.as_str().and_then(|s| s.parse().ok()))
            })
            .filter(|i| ids.contains(i))
            .collect();
        let p = s(g, "pain").trim();
        if !members.is_empty() && !p.is_empty() {
            seen.extend_from_slice(&members);
            vals.push(json!({"pain":p,"ids":members,"count":members.len()}))
        }
    }
    let mut expected = ids.to_vec();
    seen.sort();
    expected.sort();
    if seen != expected {
        return None;
    }
    vals.sort_by_key(|v| std::cmp::Reverse(v["count"].as_i64().unwrap_or(0)));
    Some(vals)
}
pub fn merged(occ: &[Value], model: &mut Model<'_>, qid: i64) -> Vec<Value> {
    let pain = |v: &Value| or(s(&v["pain"], "pain_point"), "学生未说明具体卡点").to_string();
    let single = || {
        occ.iter()
            .map(|o| json!({"pain":pain(o),"ids":[o["id"]],"count":1}))
            .collect()
    };
    if occ.len() < 2 {
        return single();
    }
    let lines = occ
        .iter()
        .map(|o| format!("#{}：{}", id(o), pain(o)))
        .collect::<Vec<_>>();
    groups(
        model,
        "archive_merge_pains",
        qid,
        "MERGE_PROMPT",
        &lines,
        &occ.iter().map(id).collect::<Vec<_>>(),
    )
    .unwrap_or_else(single)
}
