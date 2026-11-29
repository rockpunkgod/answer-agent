use super::*;
use crate::{
    completion::wire_json,
    config::truthy,
    cursor::{
        delivery,
        ledger::{kv, put},
    },
    history_api::ApiError,
    store::rows,
};
use chrono::{Local, SecondsFormat};
use rusqlite::{Transaction, params};
use serde_json::json;
use std::collections::HashSet;

type Result<T> = std::result::Result<T, ApiError>;
fn parsed(obj: &Value, key: &str, fallback: &Value) -> Result<Value> {
    match obj[key].as_str() {
        Some(raw) if !raw.is_empty() => Ok(serde_json::from_str(raw)?),
        _ => Ok(fallback.clone()),
    }
}
fn now() -> f64 {
    chrono::Utc::now().timestamp_micros() as f64 / 1e6
}
fn stamp() -> String {
    Local::now().to_rfc3339_opts(SecondsFormat::Secs, false)
}
fn event(tx: &Transaction, at: &str, level: &str, msg: &str, row: &Value) -> Result<()> {
    delivery::event(tx, at, level, msg, row).map_err(|e| ApiError {
        status: 500,
        message: e.to_string(),
    })
}
pub fn queue_missing_photos(tx: &Transaction, id: i64) -> Result<Option<i64>> {
    let marker = format!("photo_makeup_for:{id}");
    if let Some(found) = kv(tx, &marker)?
        .and_then(|v| v.as_i64())
        .filter(|v| *v != 0)
    {
        return Ok(Some(found));
    }
    let Some(row) = rows(tx, "SELECT * FROM questions WHERE id=?", [id])?.pop() else {
        return Ok(None);
    };
    if row["status"] != "SENT"
        || kv(tx, &format!("photo_sources:{id}"))?.is_some_and(|v| truthy(&v))
    {
        return Ok(None);
    }
    let context = parsed(&row, "context_plan", &json!({}))?;
    let frozen = parsed(&row, "answer_messages", &json!([]))?;
    let plan = parsed(&row, "plan", &json!([]))?;
    let mut tasks = parts(&plan).to_vec();
    let ids = parts(&context["catalog_ids"]);
    if tasks.is_empty()
        || parts(&frozen).is_empty()
        || Some(parts(&frozen).len() as i64) != row["sent_segments"].as_i64()
        || ids.is_empty()
        || !tasks
            .iter()
            .all(|t| t["images"].is_array() && t["targets"].is_string())
    {
        return Ok(None);
    }
    let own = rows(
        tx,
        "SELECT id,question_id,kind,text,role,quote FROM messages WHERE question_id=? AND role='student' ORDER BY id",
        [id],
    )?;
    if ["image", "text"]
        .iter()
        .any(|k| own.iter().filter(|p| &p["kind"] == *k).count() < 2)
    {
        return Ok(None);
    }
    let mut catalog = vec![];
    let mut original = HashMap::new();
    for (i, mid) in ids.iter().enumerate() {
        if let Some(mid) = mid.as_i64() {
            original.insert(mid, i + 1);
            if let Some(p) = own.iter().find(|p| p["kind"] == "image" && p["id"] == mid) {
                let mut p = p.clone();
                p["image_number"] = json!(i + 1);
                catalog.push(p);
            }
        }
    }
    let later = rows(
        tx,
        "SELECT plan,context_plan,status FROM questions WHERE group_name=? AND student=? AND id>? AND status IN ('SENT','HUMAN')",
        params![s(&row, "group_name"), s(&row, "student"), id],
    )?;
    for other in later {
        if other["status"] == "HUMAN" {
            event(
                tx,
                &stamp(),
                "WARN",
                "老师已经接手后续答疑，旧工单的照片补讲需结合人工回复核对",
                &row,
            )?;
            return Ok(None);
        }
        let ctx = parsed(&other, "context_plan", &json!({}))?;
        let later_ids = parts(&ctx["catalog_ids"]);
        for task in parts(&parsed(&other, "plan", &json!([]))?) {
            let nums: Vec<_> = parts(&task["images"])
                .iter()
                .filter_map(Value::as_u64)
                .filter(|i| *i > 0)
                .filter_map(|i| {
                    later_ids
                        .get(i as usize - 1)?
                        .as_i64()
                        .and_then(|m| original.get(&m))
                })
                .collect();
            if !nums.is_empty() && task["targets"].is_string() {
                let mut t = task.clone();
                t["images"] = json!(nums);
                tasks.push(t)
            }
        }
    }
    let q = json!({"id":id,"parts":own,"image_catalog":catalog});
    let mut missing = vec![];
    bind_photo_requests(&q, &tasks, &mut missing);
    if missing.is_empty() {
        return Ok(None);
    }
    let mut chosen = vec![];
    let mut words = BTreeSet::new();
    for t in &mut missing {
        words.extend(ns(&t["request_ids"]));
        let mut indices = vec![];
        for old in parts(&t["images"]).iter().filter_map(Value::as_u64) {
            let pos = chosen.iter().position(|n| *n == old).unwrap_or_else(|| {
                chosen.push(old);
                chosen.len() - 1
            });
            indices.push(pos + 1);
        }
        t["images"] = json!(indices);
    }
    let selected: Vec<_> = chosen.iter().map(|i| &ids[*i as usize - 1]).collect();
    let linked = json!({"photo_makeup_of":id,"catalog_ids":selected,"source_question_ids":[id],"scope":"specific"});
    let reason = format!(
        "补讲 #{id} 学生明确点名、原图题干可定位的 {} 组题",
        missing.len()
    );
    let at = now();
    tx.execute("INSERT INTO questions(group_name,student,status,created_at,updated_at,kind,targets,reason,ack_state,ack_at,context_searched,plan,context_plan) VALUES(?,?,'CLASSIFIED',?,?,?,?,?,'SENT',?,1,?,?)",
        params![s(&row,"group_name"),s(&row,"student"),stamp(),at,s(&missing[0],"type"),s(&missing[0],"targets"),reason,row["ack_at"].as_f64().filter(|v|*v!=0.).unwrap_or(at),wire_json(&json!(missing)),wire_json(&linked)])?;
    let new = tx.last_insert_rowid();
    put(tx, &marker, &json!(new))?;
    put(
        tx,
        &format!("photo_sources:{new}"),
        &json!({"source":id,"images":selected,"words":words}),
    )?;
    event(
        tx,
        &stamp(),
        "INFO",
        &format!("{reason}，已安排 #{new}，沿用原题回执"),
        &json!({"id":new,"group_name":row["group_name"]}),
    )?;
    Ok(Some(new))
}
fn verified(q: &Value, task: &Value) -> bool {
    if task["type"] != "完形填空" || !numbers(s(task, "targets")).contains(&46) {
        return false;
    }
    let selected = ns(&task["images"]);
    if !matches!(selected.len(), 2 | 3) {
        return false;
    }
    let photos: Vec<_> = parts(&q["image_catalog"])
        .iter()
        .filter(|p| {
            p["image_number"]
                .as_i64()
                .is_some_and(|n| selected.contains(&n))
        })
        .collect();
    if photos.len() != selected.len() {
        return false;
    }
    let mut digests = HashSet::new();
    for p in photos {
        let Some(digest) = crate::materials::fingerprint(p) else {
            return false;
        };
        digests.insert(digest);
    }
    let passage = SPEC["SQUIER_PASSAGE"].as_str().unwrap();
    let opts: HashSet<_> = parts(&SPEC["SQUIER_OPTIONS"])
        .iter()
        .filter_map(Value::as_str)
        .collect();
    digests.contains(passage)
        && digests.iter().any(|d| opts.contains(d.as_str()))
        && digests
            .iter()
            .all(|d| d == passage || opts.contains(d.as_str()))
}
fn attributed(text: &str, source: &str, letter: char) -> bool {
    let src = SPEC[source].as_str().unwrap();
    let link = SPEC["_LINK"].as_str().unwrap();
    let choice = format!(r"(?<![A-Za-z]){letter}(?![A-Za-z])");
    matched(
        &format!(r"{src}{link}{choice}|{choice}(?:\s*[（(][A-Za-z]+[)）])?{link}{src}"),
        text,
    )
}
pub fn source_disclosure_parts(q: &Value, task: &Value, parts: &[String]) -> (Vec<String>, String) {
    let mut updated = parts.to_vec();
    if !verified(q, task) {
        return (updated, String::new());
    }
    let mut spans: Vec<Vec<usize>> = vec![];
    let mut active = false;
    for (i, p) in parts.iter().enumerate() {
        if p.trim().is_empty() {
            continue;
        }
        let head = re("_QUESTION_START").captures(p).unwrap_or_default();
        if head.is_some() || re("_SECTION_END").is_match(p).unwrap_or(false) {
            active = head.is_some_and(|h| &h[1] == "46");
            if active {
                spans.push(vec![i]);
            }
            continue;
        }
        if active && re("_FOLLOW_ON").is_match(p).unwrap_or(false) {
            spans.last_mut().unwrap().push(i)
        } else {
            active = false
        }
    }
    let mut matches = spans.iter().filter_map(|span| {
        let text = span
            .iter()
            .map(|i| parts[*i].as_str())
            .collect::<Vec<_>>()
            .join(" ");
        (matched(r"(?i)\bstation employee\b.+?\bchaos made\b", &text)
            || (matched(r"(?i)\bresponse\b", &text) && matched(r"(?i)\bcommunication\b", &text)))
        .then_some((*span.last().unwrap(), text))
    });
    let Some((i, text)) = matches.next() else {
        return (updated, String::new());
    };
    if matches.next().is_some() {
        return (updated, String::new());
    }
    let mut add = vec![];
    if !attributed(&text, "_PAPER", 'A') {
        add.push("你这张卷子第46空旁的红笔标的是 A（response）")
    }
    if !attributed(&text, "_REFERENCE", 'D') {
        add.push("完整同文资料给的是 D（communication）")
    }
    if add.is_empty() {
        return (updated, String::new());
    }
    let add = format!("{}。", add.join("，"));
    if !updated[i]
        .trim_end()
        .ends_with(['。', '！', '？', '.', '!', '?'])
    {
        updated[i].push('。')
    }
    updated[i].push_str(&add);
    (updated, format!("第46空已补充来源：{add}"))
}
pub fn disclose_pending_reference(tx: &Transaction, id: i64, max_chars: usize) -> Result<Value> {
    let status = |reason: &str| json!({"id":id,"result":reason});
    let Some(row) = rows(tx, "SELECT * FROM questions WHERE id=?", [id])?.pop() else {
        return Ok(status("closed"));
    };
    if !matches!(s(&row, "status"), "ANSWERED" | "SENDING") {
        return Ok(status("closed"));
    }
    if kv(tx, &format!("delivery_pending:{id}"))?.is_some_and(|v| truthy(&v)) {
        return Ok(status("awaiting_readback"));
    }
    let frozen = parsed(&row, "answer_messages", &json!([]))?;
    let answer = s(&row, "answer");
    if parts(&frozen).is_empty() || answer.is_empty() {
        return Ok(status("no_frozen_answer"));
    }
    let Some(originals) = parts(&frozen)
        .iter()
        .map(|v| v.as_str().map(str::to_owned))
        .collect::<Option<Vec<_>>>()
    else {
        return Ok(status("no_change"));
    };
    let mut catalog = vec![];
    let ctx = parsed(&row, "context_plan", &json!({}))?;
    for (i, mid) in parts(&ctx["catalog_ids"]).iter().enumerate() {
        if let Some(mid)=mid.as_i64()&&let Some(mut p)=rows(tx,"SELECT m.id,m.image_path FROM messages m JOIN questions q ON q.id=m.question_id WHERE m.id=? AND m.kind='image' AND q.group_name=? AND q.student=? AND q.id<=?",params![mid,s(&row,"group_name"),s(&row,"student"),id])?.pop(){p["image_number"]=json!(i+1);catalog.push(p)}
    }
    let payload = json!({"id":id,"image_catalog":catalog});
    for task in parts(&parsed(&row, "plan", &json!([]))?) {
        let (mut updated, note) = source_disclosure_parts(&payload, task, &originals);
        if note.is_empty() {
            continue;
        }
        let mut idx = originals
            .iter()
            .zip(&updated)
            .enumerate()
            .filter_map(|(i, (a, b))| (a != b).then_some(i));
        let Some(i) = idx.next() else { continue };
        if idx.next().is_some() {
            continue;
        }
        let sent = row["sent_segments"].as_u64().unwrap_or(0) as usize;
        if i < sent {
            return Ok(json!({"id":id,"result":"already_delivered","segment":i+1}));
        }
        let orig = originals[i].as_str();
        let Some(addition) = updated[i].strip_prefix(orig) else {
            return Ok(status("ambiguous_paragraph"));
        };
        let mut raw = orig;
        if i == 0 && !answer.contains(raw) {
            let first = answer.split("\n\n").next().unwrap_or("");
            if !first.is_empty() && orig.ends_with(first) {
                raw = first;
            }
        }
        if answer.matches(raw).count() != 1 {
            return Ok(status("ambiguous_paragraph"));
        }
        let answer = answer.replacen(raw, &format!("{raw}{addition}"), 1);
        if updated[i].chars().count() > max_chars {
            let mut split = vec![orig.to_string()];
            split.extend(crate::segments::segments(addition.trim(), max_chars as i64));
            updated.splice(i..=i, split);
        }
        tx.execute(
            "UPDATE questions SET answer=?,answer_messages=?,updated_at=? WHERE id=?",
            params![answer, wire_json(&json!(updated)), now(), id],
        )?;
        event(
            tx,
            &stamp(),
            "INFO",
            &format!("第{}段发送前已补全：{note}", i + 1),
            &row,
        )?;
        return Ok(
            json!({"id":id,"result":"updated","segment":i+1,"sent":sent,"total":updated.len()}),
        );
    }
    Ok(status("no_change"))
}
