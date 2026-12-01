//! Run the grade stage on the current and explicitly linked originals in the student's catalogue.
use super::{items, now, s};
use crate::{
    brain::model,
    config::{Settings, truthy},
    service::log::Log,
    usage::Usage,
};
use answer_vision::{checked_papers, detector::PageOcr, grade_page::Grader};
use serde_json::{Value, json};
use std::{
    collections::{BTreeSet, HashMap},
    path::Path,
    sync::atomic::{AtomicUsize, Ordering},
    thread,
    time::{Duration, Instant},
};
fn selected(q: &Value) -> Vec<&Value> {
    let photos = items(&q["image_catalog"]);
    let current = photos.iter().filter(|p| p["question_id"] == q["id"]);
    let links = items(&q["parts"])
        .iter()
        .filter_map(|p| p["quoted"]["question_id"].as_i64())
        .collect::<BTreeSet<_>>();
    let only_linked = !links.is_empty() || q["intent"]["category"] == 1;
    let earlier = photos.iter().rev().filter(|p| {
        p["question_id"] != q["id"]
            && (!only_linked
                || p["question_id"]
                    .as_i64()
                    .is_some_and(|id| links.contains(&id)))
    });
    current.chain(earlier).take(12).collect()
}
pub fn run(
    ocr: &mut PageOcr,
    settings: &Settings,
    q: &Value,
    verified: &Value,
    cloze: &Value,
    deadline: Option<f64>,
    rt: &Path,
    models: &Path,
) -> Value {
    let log = Log::new(&settings.home);
    let warn = |text: &str| log.write("WARNING", "autopilot", text);
    let mut usage = Usage::new(&settings.home);
    if let Some(id) = q["id"].as_i64() {
        usage = usage.for_question(id);
    }
    let ask = model::u2_reader(settings, usage, "_ask_grade");
    let has_key =
        !crate::settings_view::key(&settings.home, "u2.key", "UNISOUND_API_KEY").is_empty();
    let g = Grader {
        home: &settings.home,
        model: s(&settings.values["u2_model"]),
        timeout: Duration::from_secs_f64(
            settings.values["u2_timeout_seconds"]
                .as_f64()
                .unwrap_or(300.)
                .max(1.),
        ),
        has_key,
        max_attempts: settings.values["max_attempts"].as_u64().unwrap_or(4),
        verified,
        cloze,
        ask: &ask,
        warn: &warn,
    };
    run_with(ocr,q,truthy(&settings.values["u2_enabled"]),&g,deadline,rt,models)
}
pub fn run_with(ocr:&mut PageOcr,q:&Value,enabled:bool,g:&Grader,deadline:Option<f64>,rt:&Path,models:&Path)->Value{
    let has_key=g.has_key;let warn=g.warn;
    let mut result = json!({"status":"DISABLED","note":"未开启","images":[]});
    if !enabled {
        return result;
    }
    let photos = selected(q);
    if photos.is_empty() {
        result["status"] = "NO_IMAGE".into();
        result["note"] = if items(&q["image_catalog"]).is_empty() {
            "没有图片"
        } else {
            "本题没有关联图片"
        }
        .into();
        return result;
    }
    let previous: HashMap<_, _> = items(&q["grading"]["images"])
        .iter()
        .filter_map(|r| Some((r["message_id"].as_i64()?, r)))
        .collect();
    let end = deadline.map(|time| Instant::now() + Duration::from_secs_f64((time - now()).max(0.)));
    let index = AtomicUsize::new(0);
    let collect = |ocr: &mut PageOcr| {
        let mut out = Vec::new();
        loop {
            let idx = index.fetch_add(1, Ordering::Relaxed);
            let Some(&photo) = photos.get(idx) else { break };
            let old = photo["id"]
                .as_i64()
                .and_then(|id| previous.get(&id).copied())
                .unwrap_or(&Value::Null);
            out.push(g.one(ocr, photo, old, end));
        }
        out
    };
    let mut records = thread::scope(|scope| {
        let threads = (1..photos.len().min(4))
            .map(|_| {
                scope.spawn(|| match PageOcr::open(rt, models) {
                    Ok(mut local) => collect(&mut local),
                    Err(e) => {
                        warn(&format!(
                            "额外看图线程初始化失败，由本轮其他线程继续读取原图：{e}"
                        ));
                        vec![]
                    }
                })
            })
            .collect::<Vec<_>>();
        let mut out = collect(ocr);
        for t in threads {
            out.extend(t.join().expect("看图线程异常退出"));
        }
        out
    });
    records.sort_by_key(|r| r["image"].as_i64().unwrap_or(0));
    let graded = records.iter().filter(|r| r["status"] == "GRADED").count();
    result["status"] = if graded == records.len() {
        "GRADED"
    } else if graded == 0 {
        "FAILED"
    } else {
        "PARTIAL"
    }
    .into();
    if records.iter().any(|r| truthy(&r["retry_budget_expired"])) {
        result["retry_budget_expired"] = true.into();
    }
    let retry = records
        .iter()
        .filter(|r| has_key && truthy(&r["retryable"]) && !truthy(&r["retry_budget_expired"]))
        .filter_map(|r| r["attempt"].as_u64())
        .max();
    result["images"] = records.into();
    if !has_key && graded == 0 {
        result["status"] = "MISSING_KEY".into();
        result["note"] = "没有配置 U2-Flash Key，已保留各图已有记录".into();
        return result;
    }
    if let Some(retry) = retry {
        result["retry_seconds"] = (30_u64 * (1 << retry.min(6))).min(1800).into();
    }
    result["note"] = checked_papers::headline(&result).into();
    result
}
