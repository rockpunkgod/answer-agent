//! Offline replay on a marked database copy. The planner receives only a
//! recorded plan, and the answer builder has no completion transport.
#[cfg(feature = "native-ocr")]
mod replay {
    use answer_autopilot::{
        brain::conversation::conversation,
        config::Settings,
        cursor::ledger,
        model_prompts::{AnswerPrompts, PlanningOrder},
        planning::classifier::Planner,
        question_payload::question_payload,
        segments,
        store::{Store, rows},
    };
    use answer_vision::detector::PageOcr;
    use serde_json::{Value, json};
    use std::{
        collections::HashSet,
        error::Error,
        fs,
        io::{self, BufRead, Write},
        path::{Path, PathBuf},
    };

    fn items(v: &Value) -> &[Value] {
        v.as_array().map_or(&[], Vec::as_slice)
    }
    fn parsed(v: &Value) -> Result<Value, serde_json::Error> {
        v.as_str().map_or(Ok(Value::Null), serde_json::from_str)
    }

    struct Replay {
        settings: Settings,
        store: Store,
        ocr: PageOcr,
        thumbs: PathBuf,
        verified: Value,
        cloze: Value,
        prompts: AnswerPrompts,
        order: PlanningOrder,
    }

    impl Replay {
        fn replay(&mut self, id: i64) -> Result<Value, Box<dyn Error>> {
            let db = self.store.connection();
            let row = rows(db, "SELECT * FROM questions WHERE id=?", [id])?
                .pop()
                .ok_or("工单不在快照中")?;
            let group = row["group_name"].as_str().ok_or("工单未保存群名")?;
            let source = rows(
                db,
                "SELECT id,role,kind,image_path,sender FROM messages WHERE question_id=? ORDER BY id",
                [id],
            )?;
            let q = question_payload(
                &self.store,
                &row,
                &self.settings,
                &self.thumbs,
                &mut self.ocr,
                &self.verified,
                &self.cloze,
            )?;
            let parts: HashSet<_> = items(&q["parts"])
                .iter()
                .filter_map(|p| p["id"].as_i64())
                .collect();
            let missing_parts: Vec<_> = source
                .iter()
                .filter_map(|p| p["id"].as_i64().filter(|i| !parts.contains(i)))
                .collect();
            let images: Vec<_> = source.iter().filter(|p| p["kind"] == "image").map(|p| {
                let mid = p["id"].as_i64().unwrap_or_default();
                let catalog = items(&q["image_catalog"]).iter().find(|v| v["id"] == mid);
                let exists = |v: &Value| v.as_str().is_some_and(|s| Path::new(s).is_file());
                let status = if exists(&p["image_path"]) {
                    "original"
                } else if catalog.is_some_and(|v| exists(&v["image_path"])) {
                    "recovered"
                } else if self.thumbs.join(format!("{mid}.png")).is_file() {
                    "thumbnail"
                } else if p["image_path"].is_string() {
                    "missing_original"
                } else {
                    "no_file"
                };
                json!({"id":mid,"file":status,"number":catalog.and_then(|p| p["image_number"].as_i64()),"role":p["role"]})
            }).collect();
            let saved = parsed(&row["plan"])?;
            let tasks = if saved.is_array() {
                items(&saved)
            } else {
                items(&saved["tasks"])
            };
            let archived_task_count = tasks.len();
            let context = parsed(&row["context_plan"])?;
            let mut errors = Vec::new();
            let (mut calls, mut planner_tasks) = (0, 0);
            let mut rebuilt = Value::Null;
            if !tasks.is_empty()
                // Photo makeup jobs are queued directly as CLASSIFIED. Re-running the
                // planner would incorrectly pull in the source ticket's other requests.
                && context["photo_makeup_of"].as_i64().is_none()
                && !matches!(
                    row["status"].as_str(),
                    Some("SKIPPED" | "IGNORED" | "HUMAN")
                )
            {
                let record = json!({"needs_answer":true,"type":row["kind"],"targets":row["targets"],
                    "reason":row["reason"],"tasks":tasks,"scope":context["scope"],
                    "source_question_ids":context["source_question_ids"],"coverage":context["coverage"],
                    "context_missing":false}).to_string();
                let mut planner = Planner {
                    order: &self.order,
                    verified: &self.verified,
                    cloze: &self.cloze,
                    ocr: &mut self.ocr,
                };
                match planner.classify(&q, |_, _, _| {
                    calls += 1;
                    Ok(record.clone())
                }) {
                    Ok(v) => {
                        planner_tasks = items(&v["tasks"]).len();
                        rebuilt = v;
                    }
                    Err(e) => errors.push(json!({"stage":"plan","message":e})),
                }
            }
            let tasks = if !rebuilt.is_null() && calls == 0 && planner_tasks > 0 {
                items(&rebuilt["tasks"])
            } else {
                tasks
            };
            let mut messages = Vec::new();
            let active = !matches!(
                row["status"].as_str(),
                Some("SKIPPED" | "IGNORED" | "HUMAN")
            );
            for (i, archived) in tasks.iter().enumerate().filter(|_| active) {
                let mut task = archived.clone();
                match conversation(
                    &mut self.ocr,
                    &self.settings,
                    &mut self.prompts,
                    &q,
                    &mut task,
                    i + 1,
                    tasks.len(),
                ) {
                    Ok(prompt)
                        if prompt.first().is_some_and(|v| v["role"] == "system")
                            && prompt.last().is_some_and(|v| {
                                v["role"] == "user"
                                    && (v["content"].as_str().is_some_and(|t| !t.trim().is_empty())
                                        || v["content"].as_array().is_some_and(|a| !a.is_empty()))
                            }) =>
                    {
                        let content = &prompt.last().unwrap()["content"];
                        let image_parts = items(content)
                            .iter()
                            .filter(|v| v["type"] == "image_url")
                            .count();
                        messages.push(json!({"task":i+1,"type":task["type"],"targets":task["targets"],
                            "images":task["images"],"request_messages":prompt.len(),"attachments":image_parts}));
                    }
                    Ok(_) => {
                        errors.push(json!({"stage":"answer","task":i+1,"message":"无有效送模内容"}))
                    }
                    Err(e) => errors.push(json!({"stage":"answer","task":i+1,"message":e})),
                }
            }
            let receipts =
                ledger::answers_before(db, group, "2099-01-01T00:00:00+09:00", Some(&[id]), None)?;
            let frozen = segments::answer_messages(
                &row,
                self.settings.values["max_message_chars"]
                    .as_i64()
                    .unwrap_or(1500),
            )?;
            let mut seen = HashSet::new();
            let mut repeated = 0;
            let mut matches = 0;
            for e in &receipts {
                if !seen.insert((e["index"].as_i64(), e["text"].as_str())) {
                    repeated += 1;
                }
                if let Some(i) = e["index"].as_u64()
                    && frozen.get(i as usize) == Some(&e["text"])
                {
                    matches += 1;
                }
            }
            Ok(
                json!({"id":id,"status":row["status"],"parts":source.len(),"missing_parts":missing_parts,
                "history":items(&q["history"]).len(),"images":images,"saved_tasks":archived_task_count,
                "recorded_plan_calls":calls,"rebuilt_tasks":planner_tasks,"prepared":messages,"errors":errors,
                "receipt_count":receipts.len(),"receipt_matches_frozen":matches,"receipt_repeated":repeated,
                "sent_segments":row["sent_segments"],"frozen_segments":items(&frozen).len(),"has_frozen":row["answer_messages"].is_string()}),
            )
        }
    }

    pub fn run() -> Result<(), Box<dyn Error>> {
        let args: Vec<_> = std::env::args_os().skip(1).map(PathBuf::from).collect();
        let [home, thumbs, bundle, library, models] = args.as_slice() else {
            return Err("expected five offline resource paths".into());
        };
        if !home.join("test-owned").is_file() {
            return Err("requires a marked database copy".into());
        }
        let settings = Settings::load(home);
        let mut work = Replay {
            store: Store::open(&home.join("autopilot.db"))?,
            ocr: PageOcr::open(library, models).map_err(|e| e.to_string())?,
            verified: serde_json::from_slice(&fs::read(bundle.join("verified_papers.json"))?)?,
            cloze: serde_json::from_slice(&fs::read(bundle.join("cloze_transcripts.json"))?)?,
            prompts: AnswerPrompts::new(
                PathBuf::from(settings.values["skill_root"].as_str().unwrap_or_default()),
                bundle.to_owned(),
            ),
            order: PlanningOrder::default(),
            settings,
            thumbs: thumbs.to_owned(),
        };
        let mut out = io::BufWriter::new(io::stdout().lock());
        for line in io::stdin().lock().lines() {
            let id: i64 = line?.parse()?;
            let v = work.replay(id).unwrap_or_else(
                |e| json!({"id":id,"errors":[{"stage":"load","message":e.to_string()}]}),
            );
            serde_json::to_writer(&mut out, &v)?;
            out.write_all(b"\n")?;
            out.flush()?;
        }
        Ok(())
    }
}

#[cfg(feature = "native-ocr")]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    replay::run()
}

#[cfg(not(feature = "native-ocr"))]
fn main() {
    std::process::exit(2);
}
