//! Offline question actions. Accept only an explicitly marked private snapshot.
use answer_autopilot::{
    service::question_review as review,
    store::{Store, rows},
};
use rusqlite::params;
use serde_json::{Value, json};
use std::{env, fs, path::PathBuf};
fn main() -> Result<(), String> {
    let dir = PathBuf::from(env::args_os().nth(1).ok_or("private directory")?);
    if !dir.join("review-shadow-only").is_file() {
        return Err("shadow marker missing".into());
    }
    let input: Value =
        serde_json::from_slice(&fs::read(dir.join("in.json")).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?;
    let mut db = Store::open(&dir.join("autopilot.db")).map_err(|e| e.to_string())?;
    let mut outputs = vec![];
    let verified: Value = serde_json::from_slice(include_bytes!(
        "../../helpdesk/autopilot/verified_papers.json"
    ))
    .unwrap();
    for test in input.as_array().ok_or("cases")? {
        let id = test["id"].as_i64().unwrap();
        let mut missing = vec![];
        let q = &test["payload"];
        let tasks = test["tasks"].as_array().unwrap();
        let tx = db
            .connection_mut()
            .transaction()
            .map_err(|e| e.to_string())?;
        let before: i64 = tx
            .query_row("SELECT COALESCE(MAX(id),0) FROM events", [], |r| r.get(0))
            .map_err(|e| e.to_string())?;
        for setup in test["setup"].as_array().into_iter().flatten() {
            let val = setup["values"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| match v {
                    Value::Number(n) => rusqlite::types::Value::Integer(n.as_i64().unwrap()),
                    Value::String(s) => rusqlite::types::Value::Text(s.clone()),
                    Value::Null => rusqlite::types::Value::Null,
                    _ => panic!("unexpected SQL value"),
                })
                .collect::<Vec<_>>();
            tx.execute(
                setup["sql"].as_str().unwrap(),
                rusqlite::params_from_iter(&val),
            )
            .map_err(|e| e.to_string())?;
        }
        let supplement = review::queue_missing_photos(&tx, id).map_err(|e| e.message)?;
        let disclose = review::disclose_pending_reference(
            &tx,
            id,
            test["max"].as_u64().unwrap_or(1500) as usize,
        )
        .map_err(|e| e.message)?;
        let answer = rows(
            &tx,
            "SELECT answer,answer_messages FROM questions WHERE id=?",
            [id],
        )
        .map_err(|e| e.to_string())?
        .pop()
        .unwrap_or_default();
        let new=rows(&tx,"SELECT kind,targets,reason,plan,context_plan,ack_state,context_searched FROM questions WHERE id=?",[supplement]).map_err(|e|e.to_string())?.pop();
        let events = rows(
            &tx,
            "SELECT level,text,question_id FROM events WHERE id>? ORDER BY id",
            params![before],
        )
        .map_err(|e| e.to_string())?;
        let texts = [false, true].map(|writing| {
            review::check_summary(
                test["answer"].as_str().unwrap_or(""),
                test["summary"].as_str().unwrap_or(""),
                writing,
            )
        });
        let bound = review::bind_photo_requests(q, tasks, &mut missing);
        let skip = test["skip"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(Value::as_i64)
            .collect();
        let named = review::named_only_numbers(q);
        let planning = json!({"named":named,"followup":review::followup_batch(q),
            "method":tasks.iter().map(|t|review::unpictured_method_question(q,t)).collect::<Vec<_>>(),
            "numbered":review::numbered_photo_tasks(q,tasks,&skip),"restrict":review::restrict_named_tasks(tasks,&named),
            "respect":review::respect_numbered_questions(q,tasks,&verified),
            "marked":review::bind_marked_tasks(q,tasks,&skip,None),
            "whole":review::bind_marked_tasks(q,tasks,&skip,Some(id)),
            "printed":q["image_catalog"].as_array().unwrap().iter().map(|p|review::printed(p["text"].as_str().unwrap_or(""))).collect::<Vec<_>>()});
        outputs.push(json!({"notes":texts,"bound":bound,"missing":missing,"supplement":supplement,"new":new,"disclose":disclose,"answer":answer,"events":events,"planning":planning}));
        tx.rollback().map_err(|e| e.to_string())?;
    }
    fs::write(dir.join("out.json"), serde_json::to_vec(&outputs).unwrap())
        .map_err(|e| e.to_string())?;
    Ok(())
}
