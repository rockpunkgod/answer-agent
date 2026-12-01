//! Rebuild the conversation and its numbered source photos at the time a student asked.
use crate::{
    cursor::ledger::{answers_before, event_timestamp},
    photo_catalog, quotes,
    store::{Store, rows},
};
use chrono::{Local, SecondsFormat, TimeDelta, TimeZone};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use std::collections::{BTreeSet, HashMap, HashSet};

const HISTORY_FIELDS: &str =
    "id, answer, summary, kind, targets, plan, context_plan, status, created_at, sent_at";
fn s(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}
fn items(v: &Value) -> &[Value] {
    v.as_array().map(Vec::as_slice).unwrap_or_default()
}
fn stamp(v: &Value) -> Option<f64> {
    v.as_f64()
        .filter(|f| f.is_finite())
        .or_else(|| event_timestamp(s(v)))
}

fn sources(db: &Connection, source: &Value, with_photos: bool) -> rusqlite::Result<Vec<Value>> {
    let mut wanted: HashSet<i64> = items(&source["words"])
        .iter()
        .filter_map(Value::as_i64)
        .collect();
    if with_photos {
        wanted.extend(items(&source["images"]).iter().filter_map(Value::as_i64));
    }
    if wanted.is_empty() {
        return Ok(vec![]);
    }
    let mut parts = rows(
        db,
        "SELECT id,question_id,kind,text,role,image_path,quote,seen_at FROM messages WHERE question_id=? AND role='student' ORDER BY id",
        params![source["source"].as_i64()],
    )?;
    parts.retain(|part| part["id"].as_i64().is_some_and(|mid| wanted.contains(&mid)));
    Ok(parts)
}

pub struct Evidence {
    pub parts: Vec<Value>,
    pub history: Vec<Value>,
    pub catalog: Vec<Value>,
    pub plan: Value,
    pub own_ids: BTreeSet<i64>,
}

pub fn before_photo_reviews(
    store: &Store,
    row: &Value,
    self_name: &str,
    message_limit: i64,
) -> Result<Evidence, Box<dyn std::error::Error>> {
    let db = store.connection();
    let id = row["id"].as_i64().ok_or("missing ticket id")?;
    let group = s(&row["group_name"]);
    let mut parts = rows(
        db,
        "SELECT id,question_id,kind,text,role,image_path,quote,seen_at FROM messages WHERE question_id=? ORDER BY (role='context') DESC,id",
        [id],
    )?;
    let new_input = !parts.is_empty();
    let makeup = store
        .get(&format!("photo_sources:{id}"))?
        .unwrap_or(Value::Null);
    if makeup.is_object() {
        let mut extra = sources(db, &makeup, true)?;
        extra.append(&mut parts);
        parts = extra;
    }
    let linked = quotes::resolve(db, self_name, message_limit, row, &mut parts)?;
    let start = stamp(&row["created_at"])
        .and_then(|sec| Local.timestamp_opt(sec.floor() as i64, 0).single())
        .unwrap_or_else(Local::now);
    let since = (start - TimeDelta::hours(24)).to_rfc3339_opts(SecondsFormat::Secs, false);
    let mut history = rows(
        db,
        &format!(
            "SELECT {HISTORY_FIELDS} FROM questions WHERE group_name=? AND student=? AND id<? AND created_at>=? ORDER BY id DESC LIMIT 50"
        ),
        params![group, s(&row["student"]), id, since],
    )?;
    let mut have: BTreeSet<i64> = history.iter().filter_map(|r| r["id"].as_i64()).collect();
    let mut own_ids = have.clone();
    own_ids.insert(id);
    for &extra in &linked {
        if extra != id
            && !have.contains(&extra)
            && let Some(record) = rows(
                db,
                &format!("SELECT {HISTORY_FIELDS} FROM questions WHERE id=?"),
                [extra],
            )?
            .pop()
        {
            history.push(record);
            have.insert(extra);
        }
    }
    history.sort_by_key(|r| r["id"].as_i64());
    if makeup.is_object() && !new_input {
        history.clear();
    }
    let cutoff = parts
        .iter()
        .find(|p| p["role"] != "context" && !s(&p["seen_at"]).is_empty())
        .map(|p| s(&p["seen_at"]))
        .unwrap_or("");
    let cutoff_stamp = event_timestamp(cutoff);
    let history_ids: Vec<_> = history.iter().filter_map(|r| r["id"].as_i64()).collect();
    let mut confirmed: HashMap<i64, Vec<String>> = HashMap::new();
    for e in answers_before(db, group, cutoff, Some(&history_ids), None)? {
        if let Some(qid) = e["question_id"].as_i64() {
            confirmed
                .entry(qid)
                .or_default()
                .push(s(&e["text"]).to_owned());
        }
    }
    let mut turns = Vec::new();
    let mut photos = Vec::new();
    for old in &history {
        let qid = old["id"].as_i64().ok_or("invalid historical ticket id")?;
        let mut asked = rows(
            db,
            "SELECT id,question_id,kind,text,image_path FROM messages WHERE question_id=? ORDER BY id",
            [qid],
        )?;
        if asked.is_empty()
            && let Some(source) = store.get(&format!("photo_sources:{qid}"))?
        {
            asked = sources(db, &source, false)?;
        }
        let status = s(&old["status"]);
        let partial = !matches!(status, "SENT" | "HUMAN")
            || linked.contains(&qid)
            || (status == "SENT"
                && !stamp(&old["sent_at"])
                    .zip(cutoff_stamp)
                    .is_some_and(|(sent, limit)| sent <= limit));
        let mut delivered = if partial {
            confirmed.remove(&qid).unwrap_or_default()
        } else {
            vec![]
        };
        if partial && delivered.is_empty() {
            delivered.extend(
                parts
                    .iter()
                    .filter(|p| {
                        p["quoted"]["source"] == "answer" && p["quoted"]["question_id"] == qid
                    })
                    .map(|p| s(&p["quoted"]["text"]).to_owned()),
            );
        }
        photos.extend(asked.iter().filter(|p| p["kind"] == "image").cloned());
        turns.push(
            json!({"id":qid,"parts":asked,"partial":partial,"delivered":!delivered.is_empty(),
            "answer":if partial{delivered.join("\n\n")}else{s(&old["answer"]).to_owned()},
            "summary":if partial{""}else{s(&old["summary"])},"kind":s(&old["kind"]),
            "targets":s(&old["targets"]),"status":status,"at":s(&old["created_at"]),
            "plan":s(&old["plan"]),"context_plan":s(&old["context_plan"])}),
        );
    }
    photos.extend(parts.iter().filter(|p| p["kind"] == "image").cloned());
    let catalog = photo_catalog::assemble(db, row, photos, &parts, &makeup)?;
    let mut result = Evidence {
        parts,
        history: turns,
        catalog: catalog.pictures,
        plan: catalog.context,
        own_ids,
    };
    result.update_numbered_sources();
    Ok(result)
}

impl Evidence {
    /// The Python reference reuses the same source objects in the catalog and
    /// conversation. Reflect catalog enrichment only on the selected occurrence.
    pub fn update_numbered_sources(&mut self) {
        let known: HashMap<_, _> = self
            .catalog
            .iter()
            .filter_map(|p| Some((p["id"].as_i64()?, p)))
            .collect();
        for p in self
            .history
            .iter_mut()
            .flat_map(|h| h["parts"].as_array_mut().into_iter().flatten())
            .chain(&mut self.parts)
        {
            if let Some(photo) = p["id"].as_i64().and_then(|id| known.get(&id)) {
                for name in [
                    "image_number",
                    "image_path",
                    "text",
                    "crop_source_id",
                    "crop_source_question",
                ] {
                    if let Some(v) = photo.get(name) {
                        p[name] = v.clone();
                    }
                }
            }
        }
    }
}
