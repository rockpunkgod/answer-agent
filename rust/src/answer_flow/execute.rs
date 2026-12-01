//! Execute saved worksheet plans against the same teacher used by the request builder.
use super::*;
use crate::{
    brain::{
        Transport,
        model::{self, Teacher},
    },
    config::truthy,
    cursor::{delivery, ledger},
    intake_text::question_numbers,
    local_intent::LocalModel,
    planning::is_writing,
    segments::{self, UnclearPart, WritingBlock},
    worker::writing,
};
use answer_vision::{choice_visual, writing::binding};
use rusqlite::params;
use serde_json::json;

mod draft;

fn current(ctx: &Review) -> Result<bool> {
    ctx.db.query_row("SELECT EXISTS(SELECT 1 FROM questions WHERE id=? AND updated_at IS ? AND status='ANSWERING')",
        params![ctx.row["id"].as_i64(),ctx.row["updated_at"].as_f64()], |r|r.get(0))
        .map_err(|e|e.to_string())
}

pub fn run<T: Transport>(
    ctx: &Review,
    teacher: &mut Teacher<T>,
    local: &impl LocalModel,
    q: &mut Value,
    tasks: Vec<Value>,
    missing: &str,
) -> Result<Option<(String, String)>> {
    let mut tasks = tasks;
    for task in &mut tasks {
        let wanted = question_numbers(s(task, "targets")).map_err(|e| e.to_string())?;
        choice_visual::scope_reading_pages(list(&q["image_catalog"]), task, &wanted);
    }
    keys::bind_task_evidence(q, &tasks);
    let photos = writing::current_photos(q)
        .into_iter()
        .cloned()
        .collect::<Vec<_>>();
    let sheet_note = binding::separate_prompt_sheet(q, &mut tasks, &writing::words(q), &photos);
    let total = tasks.len();
    let mut bodies = Vec::new();
    let mut summaries = Vec::new();
    let mut blocks = Vec::<WritingBlock>::new();
    let mut unclear = Vec::<UnclearPart>::new();
    let mut checks = Vec::new();
    let max = ctx.cfg.values["max_message_chars"].as_i64().unwrap_or(500);
    let prefix = delivery::prefix(
        ctx.cfg.values["reply_prefix"].as_str().unwrap_or_default(),
        s(ctx.row, "student"),
    )
    .map_err(|e| e.to_string())?;
    for (i, t) in tasks.iter_mut().enumerate() {
        let part = Review {
            cfg: ctx.cfg,
            db: ctx.db,
            row: ctx.row,
            index: i + 1,
            total,
        };
        if !current(ctx)? {
            return Ok(None);
        }
        t["_multipart"] = (total > 1).into();
        part.activity(&format!(
            "正在作答第 {}/{} 个任务，{} {}",
            i + 1,
            total,
            s(t, "type"),
            s(t, "targets")
        ))?;
        let draft = draft::one(&part, teacher, local, q, t)?;
        if !current(ctx)? {
            return Ok(None);
        }
        let body = draft.body;
        let summary = draft.summary;
        if let Some(reason) = draft.unclear {
            unclear.push(reason);
        }
        checks.push(draft.check);
        if !body.is_empty() {
            if is_writing(s(t, "type")) {
                let start = segments::freeze_messages(&blocks, &prefix, max)?.len();
                let mut parts = segments::writing_blocks(&body);
                for (essay, text) in &mut parts {
                    if !*essay {
                        *text = segments::humanize(text, None);
                    }
                }
                let has_delimiters =
                    body.contains(segments::ESSAY_START) || body.contains(segments::ESSAY_END);
                bodies.push(if has_delimiters {
                    parts
                        .iter()
                        .map(|(_, v)| v.as_str())
                        .collect::<Vec<_>>()
                        .join("\n\n")
                } else {
                    body
                });
                blocks.extend(parts);
                if truthy(&t["unit"]) {
                    let end = segments::freeze_messages(&blocks, &prefix, max)?.len();
                    if let Some(units) = q["context_plan"]["writing_units"].as_array_mut() {
                        for u in units.iter_mut().filter(|u| {
                            u["origin"] == t["unit"]["origin"] && u["unit"] == t["unit"]["unit"]
                        }) {
                            u["delivery_start"] = start.into();
                            u["delivery_end"] = end.into();
                        }
                    }
                }
            } else {
                blocks.push((false, body.clone()));
                bodies.push(body);
            }
        }
        if !summary.is_empty() {
            let label = s(t, "material");
            summaries.push(if total > 1 && !label.is_empty() && meaningful(&summary) {
                format!("【{label}】{summary}")
            } else {
                summary
            });
        }
    }
    if !current(ctx)? {
        return Ok(None);
    }
    if bodies.is_empty() && truthy(&q["context_plan"]["writing_units"]) {
        return Err("作文单元尚未生成".into());
    }
    let request = reread::request(ctx, teacher, &unclear)?;
    for note in [sheet_note.as_str(), missing, &request]
        .into_iter()
        .filter(|s| !s.is_empty())
    {
        bodies.push(note.into());
        blocks.push((false, note.into()));
    }
    if blocks.iter().any(|b| b.0) || truthy(&q["context_plan"]["writing_units"]) {
        q["_answer_messages"] = json!(segments::freeze_messages(&blocks, &prefix, max)?);
    }
    q["_task_checks"] = checks.into();
    let mut summary = summaries
        .iter()
        .filter(|s| meaningful(s))
        .map(String::as_str)
        .collect::<Vec<_>>()
        .join("；");
    if summary.is_empty() && !summaries.is_empty() {
        summary = "无".into();
    }
    let gaps = [
        ("作文材料", !missing.is_empty()),
        ("看不清", !request.is_empty()),
        ("待定", summary.contains("待定")),
        ("题面", truthy(&q["context_plan"]["question_text_missing"])),
    ]
    .into_iter()
    .filter_map(|(n, b)| b.then_some(n))
    .collect::<Vec<_>>();
    let tx = ctx.db.unchecked_transaction().map_err(|e| e.to_string())?;
    let owns:bool=tx.query_row("SELECT EXISTS(SELECT 1 FROM questions WHERE id=? AND status='ANSWERING' AND updated_at IS ?)",
        params![ctx.row["id"].as_i64(),ctx.row["updated_at"].as_f64()],|r|r.get(0)).map_err(|e|e.to_string())?;
    if !owns {
        return Ok(None);
    }
    let key = format!("incomplete:{}", ctx.row["id"]);
    if gaps.is_empty() {
        tx.execute("DELETE FROM kv WHERE key=?", [key])
            .map_err(|e| e.to_string())?;
    } else {
        ledger::put(
            &tx,
            &key,
            &json!({"at":chrono::Utc::now().timestamp_millis() as f64/1000.,"gaps":gaps}),
        )
        .map_err(|e| e.to_string())?;
    }
    tx.commit().map_err(|e| e.to_string())?;
    if bodies.is_empty() {
        return Err("EMPTY_COMPLETION".into());
    }
    Ok(Some((bodies.join("\n\n"), summary)))
}

fn meaningful(summary: &str) -> bool {
    !matches!(summary.trim_matches([' ', '.', '。']), "" | "无" | "無")
}
