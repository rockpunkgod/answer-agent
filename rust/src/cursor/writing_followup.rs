//! Pair a proved missing essay half with confirmed feedback. Each supplement keeps immutable references to its parent's own pages.
use super::{
    delivery::{Error, Result},
    ledger,
    reader_roles::{notice, s},
};
use crate::{
    config::{Settings, truthy},
    store::rows,
    worker::writing,
};
use answer_vision::writing::{binding::units_to_tasks, same};
use chrono::{Local, SecondsFormat, TimeDelta, TimeZone};
use regex::Regex;
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    path::Path,
    sync::LazyLock,
};
fn items(v: &Value) -> &[Value] {
    v.as_array().map(Vec::as_slice).unwrap_or_default()
}
fn obj(v: &Value) -> Value {
    v.as_str()
        .and_then(|x| serde_json::from_str(x).ok())
        .unwrap_or(Value::Null)
}
fn since(row: &Value) -> String {
    let dt = ledger::event_timestamp_value(&row["created_at"])
        .and_then(|t| Local.timestamp_opt(t.floor() as i64, 0).single())
        .unwrap_or_else(Local::now);
    (dt - TimeDelta::hours(24)).to_rfc3339_opts(SecondsFormat::Secs, false)
}
pub fn recent_questions(db: &Connection, row: &Value) -> Result<Vec<Value>> {
    Ok(rows(
        db,
        "SELECT id,status,context_plan,sent_segments FROM questions WHERE group_name=? AND student=? AND id<? AND created_at>=? ORDER BY id DESC",
        params![
            s(row, "group_name"),
            s(row, "student"),
            row["id"].as_i64(),
            since(row)
        ],
    )?)
}
pub fn saved_units(row: &Value) -> Vec<Value> {
    items(&obj(&row["context_plan"])["writing_units"])
        .iter()
        .filter(|u| u.is_object() && u["origin"] == row["id"])
        .cloned()
        .collect()
}
fn ids(u: &Value, field: &str) -> Vec<i64> {
    items(&u[field])
        .iter()
        .filter_map(|r| r[0].as_i64())
        .collect()
}
fn same_id(a: &Value, b: &Value) -> bool {
    a["origin"] == b["origin"] && a["unit"] == b["unit"]
}
fn hash(p: &Path) -> Option<Vec<u8>> {
    let mut digest = Sha256::new();
    let mut f = File::open(p).ok()?;
    std::io::copy(&mut f, &mut digest).ok()?;
    Some(digest.finalize().to_vec())
}
fn same_pages(db: &Connection, row: &Value, a: &[i64], b: &[i64]) -> Result<bool> {
    if a.len() != b.len() || a.is_empty() {
        return Ok(false);
    }
    for (l, r) in a.iter().zip(b) {
        if l == r {
            continue;
        }
        let paths = rows(
            db,
            "SELECT m.image_path FROM messages m JOIN questions q ON q.id=m.question_id WHERE m.id IN (?,?) AND q.group_name=? AND q.student=?",
            params![l, r, s(row, "group_name"), s(row, "student")],
        )?;
        if paths.len() != 2 {
            return Ok(false);
        }
        let p = Path::new(s(&paths[0], "image_path"));
        let q = Path::new(s(&paths[1], "image_path"));
        if fs::metadata(p)
            .ok()
            .zip(fs::metadata(q).ok())
            .is_none_or(|(a, b)| a.len() != b.len())
            || hash(p).zip(hash(q)).is_none_or(|(a, b)| a != b)
        {
            return Ok(false);
        }
    }
    Ok(true)
}
pub fn already_repaired(
    db: &Connection,
    row: &Value,
    units: &[Value],
    newer: bool,
) -> Result<BTreeSet<usize>> {
    let mut out = BTreeSet::new();
    let Some(min) = units
        .iter()
        .filter(|u| truthy(&u["paired_from"]["delivered"]))
        .filter_map(|u| u["paired_from"]["question"].as_i64())
        .min()
    else {
        return Ok(out);
    };
    let qs = rows(
        db,
        "SELECT id,status,context_plan,sent_segments FROM questions WHERE group_name=? AND student=? AND id<>? AND id>=? AND status IN ('CLASSIFIED','ANSWERING','ANSWERED','SENDING','SENT','SKIPPED','HUMAN')",
        params![
            s(row, "group_name"),
            s(row, "student"),
            row["id"].as_i64(),
            min
        ],
    )?;
    for q in qs {
        for old in saved_units(&q) {
            let prev = &old["paired_from"];
            let queued = (newer || q["id"].as_i64() < row["id"].as_i64())
                && matches!(
                    s(&q, "status"),
                    "CLASSIFIED" | "ANSWERING" | "ANSWERED" | "SENDING"
                )
                && old["status"] == "pending";
            let delivered = truthy(&old["delivery_end"])
                && q["sent_segments"].as_i64() >= old["delivery_end"].as_i64();
            if !truthy(prev) || !(queued || delivered) {
                continue;
            }
            for (i, u) in units.iter().enumerate() {
                let source = &u["paired_from"];
                if truthy(&source["delivered"])
                    && prev["question"] == source["question"]
                    && prev["unit"] == source["unit"]
                    && same_pages(
                        db,
                        row,
                        &ids(&old, "source_prompt"),
                        &ids(u, "source_prompt"),
                    )?
                    && same_pages(db, row, &ids(&old, "source_draft"), &ids(u, "source_draft"))?
                {
                    out.insert(i);
                }
            }
        }
    }
    Ok(out)
}
pub fn delivered_essay(db: &Connection, row: &Value, u: &Value) -> Result<Option<Value>> {
    static REQUEST: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"请.{0,12}(?:补发|发来|发一下).{0,12}(?:习作|作文正文)").unwrap()
    });
    static ADD: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?:^|\n)【老师(?:补充|人工回复)】").unwrap());
    let Some(q)=rows(db,"SELECT id,status,plan,context_plan,answer,answer_messages,sent_segments FROM questions WHERE id=? AND group_name=? AND student=?",params![u["origin"].as_i64(),s(row,"group_name"),s(row,"student")])?.into_iter().next()else{return Ok(None)};
    let n = q["sent_segments"].as_u64().unwrap_or(0) as usize;
    if n == 0 {
        return Ok(None);
    }
    let Some(plan) = serde_json::from_str::<Vec<Value>>(
        q["plan"].as_str().filter(|s| !s.is_empty()).unwrap_or("[]"),
    )
    .ok() else {
        return Ok(None);
    };
    let Ok(sent) = serde_json::from_str::<Vec<String>>(
        q["answer_messages"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or("[]"),
    ) else {
        return Ok(None);
    };
    let units = saved_units(&q);
    let idx = plan
        .iter()
        .position(|t| t.is_object() && same_id(&t["unit"], u));
    let start = u["delivery_start"].as_i64().or_else(|| {
        idx.and_then(|i| {
            if i == 0 {
                Some(0)
            } else {
                units
                    .iter()
                    .find(|old| same_id(old, &plan[i - 1]["unit"]))
                    .and_then(|v| v["delivery_end"].as_i64())
            }
        })
    });
    let confirmed = &sent[..n.min(sent.len())];
    let pieces = if let (Some(_), Some(a), Some(b)) = (idx, start, u["delivery_end"].as_i64())
        && a >= 0
        && a < b
    {
        confirmed[(a as usize).min(confirmed.len())..(b as usize).min(confirmed.len())].to_vec()
    } else {
        let missing = units
            .iter()
            .filter(|x| truthy(&x["source_prompt"]) && !truthy(&x["source_draft"]))
            .collect::<Vec<_>>();
        if missing.len() == 1 && same_id(missing[0], u) {
            confirmed
                .iter()
                .filter(|s| s.contains("你写的那部分也发我一下") || REQUEST.is_match(s))
                .cloned()
                .collect()
        } else {
            vec![]
        }
    };
    if pieces.is_empty() {
        return Ok(None);
    }
    let parts = rows(
        db,
        "SELECT id,kind,role,text FROM messages WHERE question_id=? AND side='left' AND role IN ('student','context','record') ORDER BY id",
        [u["origin"].as_i64()],
    )?;
    let unique = units.iter().filter(|old| old["kind"] == u["kind"]).count() == 1;
    let kind = s(u, "kind").replace("读后续写", "续写");
    let adds = ADD
        .split(s(&q, "answer"))
        .skip(1)
        .filter(|s| units.len() <= 1 || unique && s.contains(&kind))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("\n\n");
    Ok(Some(
        json!({"request":writing::words(&json!({"parts":parts})),"body":pieces.join("\n\n"),"teacher":adds}),
    ))
}
pub fn refresh_delivered(db: &Connection, row: &Value, unit: &mut Value) -> Result<()> {
    let pair = &unit["paired_from"];
    if truthy(&pair["delivered"]) && truthy(&pair["unit"]) {
        for r in rows(
            db,
            "SELECT id,context_plan FROM questions WHERE id=? AND group_name=? AND student=?",
            params![
                pair["question"].as_i64(),
                s(row, "group_name"),
                s(row, "student")
            ],
        )? {
            if let Some(old) = saved_units(&r)
                .into_iter()
                .find(|o| o["unit"] == pair["unit"] && o["kind"] == unit["kind"])
                && let Some(actual) = delivered_essay(db, row, &old)?
            {
                unit["paired_from"]["delivered"] = actual;
                break;
            }
        }
    }
    Ok(())
}
fn original_text(db: &Connection, row: &Value, u: &Value, field: &str) -> Result<String> {
    let mut t = vec![];
    for mid in ids(u, field) {
        let line=db.query_row("SELECT m.text FROM messages m JOIN questions q ON m.question_id=q.id WHERE m.id=? AND q.group_name=? AND q.student=? AND q.id<=?",params![mid,s(row,"group_name"),s(row,"student"),row["id"].as_i64()],|r|r.get::<_,Option<String>>(0)).optional()?;
        let Some(line) = line else {
            return Ok(String::new());
        };
        t.push(line.unwrap_or_default())
    }
    Ok(t.join("\n"))
}
#[allow(clippy::type_complexity)]
pub fn complete_delivered(
    db: &Connection,
    row: &Value,
    pictures: &[Value],
    units: &[Value],
    history: Option<&[Value]>,
    mut undecided: impl FnMut(&str, &str) -> Option<bool>,
) -> Result<Vec<Value>> {
    static GAP: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"(?:没|未|缺|无|补发|发来).{0,12}(?:原文|题面|原题|习作|作文正文)|(?:原文|题面|习作).{0,6}(?:没发|未发|缺失|缺少)").unwrap()
    });
    let mut result = units.to_vec();
    let pics = pictures
        .iter()
        .filter(|p| same::source_photo(p))
        .collect::<Vec<_>>();
    if pics.is_empty() {
        return Ok(result);
    }
    let owned;
    let prev = if let Some(v) = history {
        v
    } else {
        owned = recent_questions(db, row)?;
        &owned
    };
    let old = prev
        .iter()
        .flat_map(|r| saved_units(r).into_iter().map(move |u| (r, u)))
        .collect::<Vec<_>>();
    let mut proposals: Vec<(
        (String, &str, i64),
        BTreeMap<Vec<i64>, (&Value, &Value, &str, Value)>,
    )> = vec![];
    for (record, u) in &old {
        let kind = s(u, "kind");
        let has_draft = truthy(&u["source_draft"]);
        if !matches!(kind, "应用文" | "读后续写")
            || !truthy(&record["sent_segments"])
            || has_draft == truthy(&u["source_prompt"])
        {
            continue;
        }
        let (known, need) = if has_draft {
            ("source_draft", "source_prompt")
        } else {
            ("source_prompt", "source_draft")
        };
        let Some(delivered) = delivered_essay(db, row, u)? else {
            continue;
        };
        if !GAP.is_match(s(&delivered, "body")) {
            continue;
        }
        let text = original_text(db, row, u, known)?;
        if text.is_empty() {
            continue;
        }
        let known_ids = ids(u, known);
        let mut eligible = vec![];
        for p in &pics {
            let Some(mid) = p["id"].as_i64() else {
                continue;
            };
            if known_ids.contains(&mid) {
                continue;
            }
            let raw = s(p, "text");
            let (prompt, draft) = if need == "source_prompt" {
                if !same::prompt_mark(kind, raw) {
                    continue;
                }
                (raw, text.as_str())
            } else {
                if !same::draft_evidence(kind, &text, p) {
                    continue;
                }
                (text.as_str(), raw)
            };
            if same::same_essay(kind, prompt, draft).or_else(|| undecided(prompt, draft))
                == Some(true)
            {
                eligible.push(mid)
            }
        }
        if eligible.len() == 1 {
            let key = (kind.to_string(), need, eligible[0]);
            let idx = proposals
                .iter()
                .position(|p| p.0 == key)
                .unwrap_or_else(|| {
                    proposals.push((key, BTreeMap::new()));
                    proposals.len() - 1
                });
            proposals[idx]
                .1
                .entry(known_ids)
                .or_insert((*record, u, known, delivered));
        }
    }
    for ((kind, need, mid), mut candidates) in proposals {
        if candidates.len() != 1 {
            continue;
        }
        let (known_ids, (record, u, known, delivered)) = candidates.pop_first().unwrap();
        if old.iter().any(|(r, o)| {
            ids(o, known) == known_ids
                && ids(o, need) == [mid]
                && (matches!(
                    s(r, "status"),
                    "CLASSIFIED" | "ANSWERING" | "ANSWERED" | "SENDING"
                ) || o["status"] == "answered")
        }) {
            continue;
        }
        let hits = result
            .iter()
            .enumerate()
            .filter(|(_, x)| {
                x["kind"] == kind
                    && ids(x, need) == [mid]
                    && (!truthy(&x[known]) || ids(x, known) == known_ids)
            })
            .map(|(i, _)| i)
            .collect::<Vec<_>>();
        if hits.len() > 1 {
            continue;
        }
        let mut new = if let Some(&i) = hits.first() {
            if truthy(&result[i]["paired_from"]["delivered"]) {
                continue;
            }
            result[i].clone()
        } else {
            let mut v = json!({"kind":kind,"label":if s(u,"label").is_empty(){&kind}else{s(u,"label")},"prompt":[],"draft":[]});
            v[need] = json!([[
                mid,
                format!(
                    "与上一轮{kind}对应的{}",
                    if need == "source_prompt" {
                        "题面"
                    } else {
                        "习作"
                    }
                )
            ]]);
            v
        };
        new[known] = u[known].clone();
        new["status"] = "pending".into();
        new["paired_from"] =
            json!({"question":record["id"],"unit":u["unit"],"delivered":delivered});
        if known == "source_draft" {
            new["first"] = s(u, "first").into();
            new["last"] = s(u, "last").into();
        }
        if let Some(&i) = hits.first() {
            result[i] = new
        } else {
            result.push(new)
        }
    }
    Ok(result)
}
pub fn rebind(
    db: &Connection,
    row: &Value,
    payload: &mut Value,
    units: &mut [Value],
) -> Result<()> {
    let catalog = payload["image_catalog"]
        .as_array_mut()
        .ok_or_else(|| Error::Input("没有作文图片目录".into()))?;
    for u in units {
        for field in ["prompt", "draft"] {
            let mut rebound = vec![];
            for r in items(&u[format!("source_{field}")]) {
                let mid = r[0]
                    .as_i64()
                    .ok_or_else(|| Error::Input("原作文图片归属未确认".into()))?;
                let idx = if let Some(p) = catalog.iter().find(|p| p["id"] == mid) {
                    p["image_number"].clone()
                } else {
                    let mut pic=rows(db,"SELECT m.id,m.question_id,m.kind,m.text,m.image_path FROM messages m JOIN questions q ON q.id=m.question_id WHERE m.id=? AND m.kind='image' AND q.group_name=? AND q.student=? AND q.id<=?",params![mid,s(row,"group_name"),s(row,"student"),row["id"].as_i64()])?.into_iter().next().ok_or_else(||Error::Input("原作文图片归属未确认".into()))?;
                    let number = json!(catalog.len() + 1);
                    pic["image_number"] = number.clone();
                    catalog.push(pic);
                    number
                };
                rebound.push(json!([idx, r[1]]));
            }
            u[field] = rebound.into()
        }
    }
    Ok(())
}
pub fn queue_known_repair(
    db: &Connection,
    row: &Value,
    context: &Value,
    st: &Settings,
    at: &str,
    when: f64,
) -> Result<Option<i64>> {
    if !truthy(&st.values["writing_vision"])
        || !items(&context["writing_units"])
            .iter()
            .any(|u| u.is_object() && truthy(&u["source_prompt"]) != truthy(&u["source_draft"]))
    {
        return Ok(None);
    }
    let Some(sent) = rows(
        db,
        "SELECT * FROM questions WHERE id=? AND status='SENT'",
        [row["id"].as_i64()],
    )?
    .into_iter()
    .next() else {
        return Ok(None);
    };
    if ledger::event_timestamp_value(&sent["created_at"]).is_none() {
        return Ok(None);
    }
    let pics = rows(
        db,
        "SELECT m.id,m.question_id,m.text,m.image_path FROM messages m JOIN questions q ON q.id=m.question_id WHERE q.group_name=? AND q.student=? AND q.id<=? AND q.created_at>=? AND m.kind='image' ORDER BY m.id DESC LIMIT 24",
        params![
            s(&sent, "group_name"),
            s(&sent, "student"),
            sent["id"].as_i64(),
            since(&sent)
        ],
    )?;
    let mut units = complete_delivered(
        db,
        &sent,
        &pics,
        &[],
        Some(std::slice::from_ref(&sent)),
        |_, _| None,
    )?;
    if units.is_empty() {
        return Ok(None);
    }
    let key = format!("writing_repair_after:{}", sent["id"]);
    let tx = Transaction::new_unchecked(db, TransactionBehavior::Immediate)?;
    if ledger::kv(&tx, &key)?.is_some() {
        return Ok(None);
    }
    let covered = already_repaired(&tx, &sent, &units, true)?;
    units = units
        .into_iter()
        .enumerate()
        .filter_map(|(i, v)| (!covered.contains(&i)).then_some(v))
        .collect();
    if units.is_empty() {
        return Ok(None);
    }
    tx.execute("INSERT INTO questions(group_name,student,status,created_at,updated_at,ack_state,ack_at) VALUES(?,?,'CLASSIFIED',?,?,'SENT',?)",params![s(&sent,"group_name"),s(&sent,"student"),at,when,sent["ack_at"].as_f64().filter(|&v|v!=0.).unwrap_or(when)])?;
    let new = tx.last_insert_rowid();
    let child = json!({"id":new,"group_name":sent["group_name"],"student":sent["student"]});
    let mut payload = json!({"image_catalog":[]});
    rebind(&tx, &child, &mut payload, &mut units)?;
    let tasks = units_to_tasks(&mut units, "", &json!(new));
    let Some(task) = tasks.first() else {
        return Err(Error::Input("已核实作文缺口但无法形成补答任务".into()));
    };
    let plan = json!({"writing_units":units,"catalog_ids":items(&payload["image_catalog"]).iter().map(|p|&p["id"]).collect::<Vec<_>>(),"source_question_ids":[sent["id"]],"scope":"specific"});
    tx.execute("UPDATE questions SET kind=?,targets='全文',reason='已发批改的缺口可由原图核实，续答',plan=?,context_plan=? WHERE id=?",params![s(task,"type"),serde_json::to_string(&tasks).unwrap(),plan.to_string(),new])?;
    ledger::put(&tx, &key, &json!(new))?;
    tx.commit()?;
    Ok(Some(new))
}
pub fn queue_unchecked(
    db: &Connection,
    row: &Value,
    wanted: &Value,
    acked: f64,
    at: &str,
    when: f64,
) -> Result<Option<(i64, Vec<i64>)>> {
    let wanted = items(wanted)
        .iter()
        .filter_map(|v| {
            v.as_i64().filter(|&n| n >= 0).or_else(|| {
                v.as_str()
                    .filter(|s| !s.is_empty() && s.chars().all(|c| c.is_ascii_digit()))
                    .and_then(|s| s.parse().ok())
            })
        })
        .collect::<BTreeSet<_>>();
    if wanted.is_empty() {
        return Ok(None);
    }
    let id = row["id"].as_i64();
    let key = format!("writing_unchecked_job:{}", row["id"]);
    let tx = Transaction::new_unchecked(db, TransactionBehavior::Immediate)?;
    if ledger::kv(&tx,&key)?.is_some()||tx.query_row("SELECT 1 FROM questions q JOIN kv k ON k.key='supplement_of:'||q.id WHERE k.value=? AND q.group_name=? AND q.student=? LIMIT 1",params![row["id"].to_string(),s(row,"group_name"),s(row,"student")],|_|Ok(())).optional()?.is_some(){return Ok(None)}
    let pics=rows(&tx,"SELECT m.id FROM messages m JOIN questions q ON q.id=m.question_id WHERE m.question_id=? AND q.group_name=? AND q.student=? AND q.status='SENT' AND m.kind='image' ORDER BY m.id",params![id,s(row,"group_name"),s(row,"student")])?.iter().filter_map(|p|p["id"].as_i64()).filter(|n|wanted.contains(n)).collect::<Vec<_>>();
    if pics.is_empty() {
        return Ok(None);
    }
    tx.execute("INSERT INTO questions(group_name,student,status,created_at,updated_at,ack_state,ack_at) VALUES(?,?,'READY',?,?,'SENT',?)",params![s(row,"group_name"),s(row,"student"),at,when,acked])?;
    let child = tx.last_insert_rowid();
    ledger::put(&tx, &format!("supplement_of:{child}"), &row["id"])?;
    ledger::put(&tx, &key, &json!({"child":child,"photos":pics}))?;
    tx.commit()?;
    Ok(Some((child, pics)))
}
pub fn auto_make_up(
    db: &Connection,
    row: &Value,
    st: &Settings,
    at: &str,
    when: f64,
) -> Result<()> {
    if ledger::kv(db, &format!("supplement_of:{}", row["id"]))?
        .as_ref()
        .is_some_and(truthy)
    {
        return Ok(());
    }
    let c = obj(&row["context_plan"]);
    if !c.is_object() {
        return Ok(());
    }
    let g = s(row, "group_name");
    if let Some(new) = queue_known_repair(db, row, &c, st, at, when)? {
        notice(
            db,
            g,
            Some(new),
            at,
            "INFO",
            &format!(
                "已从学生原材料核实 #{} 的作文缺口，新建 #{new} 接续已发内容",
                row["id"]
            ),
        )?
    }
    if truthy(&c["writing_unchecked"])
        && let Some((new, pics)) = queue_unchecked(
            db,
            row,
            &c["writing_unchecked"],
            row["ack_at"]
                .as_f64()
                .filter(|&n| n != 0.)
                .unwrap_or(when - st.values["answer_delay_seconds"].as_f64().unwrap_or(300.)),
            at,
            when,
        )?
    {
        notice(
            db,
            g,
            Some(new),
            at,
            "INFO",
            &format!(
                "{g}：#{new} 引用 #{} 的 {} 张原图补查作文，有学生习作才补批",
                row["id"],
                pics.len()
            ),
        )?
    }
    Ok(())
}
