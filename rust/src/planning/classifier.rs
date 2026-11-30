//! Build the real planning request and apply its response to the same photo catalogue.
use super::*;
use crate::{
    completion::wire_json,
    config::truthy,
    intake_text::{quoted_text, settled_numbers},
    local_intent, materials,
    model_prompts::{CLASSIFY, PlanningOrder},
    service::question_review as photo,
    worker::writing,
};
use answer_vision::{
    checked_papers, detector::PageOcr, photo_fragments, printed_choices, reading_print,
    writing::binding,
};

const REVIEW: &str = include_str!("../../resources/batch_plan_review.txt");
fn own(p: &Value) -> &str {
    s(p.get("student_text").unwrap_or(&p["text"]))
}
fn nums(v: &Value) -> BTreeSet<u32> {
    items(v)
        .iter()
        .filter_map(|v| v.as_u64().and_then(|n| n.try_into().ok()))
        .collect()
}
fn selected(tasks: &[Value]) -> BTreeSet<i64> {
    tasks
        .iter()
        .flat_map(|t| items(&t["images"]))
        .filter_map(Value::as_i64)
        .collect()
}
fn named_targets(tasks: &[Value]) -> Result<String, String> {
    let mut ns = BTreeSet::new();
    for t in tasks {
        ns.extend(named(s(&t["targets"]))?)
    }
    Ok(targets(&ns))
}
fn batch(scope: &str) -> bool {
    matches!(scope, "all_batch" | "remaining_batch")
}
fn parse_raw(raw: &str) -> (Value, String) {
    if let Ok(v) = serde_json::from_str::<Value>(raw) {
        return (v, raw.to_string());
    }
    let v = raw
        .find('{')
        .zip(raw.rfind('}'))
        .filter(|(a, b)| a <= b)
        .and_then(|(a, b)| serde_json::from_str::<Value>(&raw[a..=b]).ok())
        .unwrap_or_else(|| json!({}));
    let text = wire_json(&v);
    (v, text)
}
fn prior_tasks(q: &Value, tasks: &mut [Value]) -> Result<(), String> {
    if items(&q["parts"]).iter().any(|p| p["kind"] == "image") {
        return Ok(());
    }
    let mut previous = vec![];
    for h in items(&q["history"]).iter().rev() {
        let mut plan: Value = serde_json::from_str(s(&h["plan"])).unwrap_or_default();
        if plan.is_object() {
            plan = plan["tasks"].take()
        }
        previous.extend(
            items(&plan)
                .iter()
                .filter(|t| is_objective(s(&t["type"])))
                .cloned(),
        );
        if !truthy(&plan) && is_objective(s(&h["kind"])) {
            previous.push(json!({"type":h["kind"],"targets":field(&h["targets"],"")}))
        }
    }
    for task in tasks {
        let ns = named(s(&task["targets"]))?;
        if ns.is_empty() || is_writing(s(&task["type"])) {
            continue;
        }
        for old in &previous {
            if ns.is_subset(&named(&field(&old["targets"], ""))?) {
                task["type"] = old["type"].clone();
                break;
            }
        }
    }
    Ok(())
}
fn exclude_quoted(tasks: Vec<Value>, text: &str, quoted: &str) -> Result<Vec<Value>, String> {
    static POINT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new("这里|这个空|这句|这题|那里|上面|刚才|你说").unwrap());
    let only = named(quoted)?
        .difference(&named(text)?)
        .copied()
        .collect::<BTreeSet<_>>();
    if only.is_empty() || POINT.is_match(text) {
        return Ok(tasks);
    }
    let mut kept = Vec::new();
    for mut task in tasks {
        let ns = named(s(&task["targets"]))?;
        if !ns.is_empty() && ns.is_subset(&only) {
            continue;
        }
        if !ns.is_disjoint(&only) {
            task["targets"] = targets(&ns.difference(&only).copied().collect()).into();
        }
        kept.push(task)
    }
    if kept.is_empty() {
        let k = route("其他英语问题", text, None);
        let mut t =
            json!({"type":k,"material":"","targets":"全部","images":[],"focus":trim_to(text,300)});
        if is_writing(k) {
            t["writing_sources"] = json!([])
        }
        kept.push(t);
    }
    Ok(kept)
}
pub fn ink_notes(photos: &[Value], bank: &Value, wanted: &BTreeSet<u32>) -> String {
    let mut lines = Vec::new();
    for p in photos {
        let digest = checked_papers::page_digest(p);
        let Some(c) = items(bank)
            .iter()
            .rev()
            .find(|b| b["photo"] == digest)
            .and_then(|v| v["unclear_corrections"].as_object())
        else {
            continue;
        };
        for (n, v) in c {
            if wanted.is_empty() || n.parse::<u32>().is_ok_and(|n| wanted.contains(&n)) {
                lines.push(format!(
                    "图{}完形第{n}题：黑笔原选 {}，红笔订正未能辨清。",
                    p["image_number"],
                    s(v)
                ));
            }
        }
    }
    lines.join("\n")
}
pub struct Planner<'a> {
    pub order: &'a PlanningOrder,
    pub verified: &'a Value,
    pub cloze: &'a Value,
    pub ocr: &'a mut PageOcr,
}
impl Planner<'_> {
    /// The callback receives the exact messages, timeout and purpose before model transport.
    pub fn classify(
        &mut self,
        q: &Value,
        mut chat: impl FnMut(&[Value], u64, Option<&str>) -> Result<String, String>,
    ) -> Result<Value, String> {
        if let Some(plan) = local_intent::corrected_choice_plan(q)
            .or_else(|| checked_papers::wrong_batches::plan(q))
            .or_else(|| checked_papers::photo_only_plan(self.verified, q))
        {
            return Ok(plan);
        }
        let parts = items(&q["parts"]);
        let read = &q["reading"];
        let current_id = parts
            .iter()
            .filter(|p| p["kind"] == "image" && p["role"] != "context")
            .filter_map(|p| p["id"].as_i64())
            .collect::<HashSet<_>>();
        let current_photos = items(&q["image_catalog"])
            .iter()
            .filter(|p| p["id"].as_i64().is_some_and(|i| current_id.contains(&i)))
            .cloned()
            .collect::<Vec<_>>();
        let mut material =
            materials::material(q, Some(self.order), self.verified).map_err(|e| e.to_string())?;
        let ink = ink_notes(&current_photos, self.cloze, &BTreeSet::new());
        if !ink.is_empty() {
            material.push('\n');
            material.push_str(&ink)
        }
        let layout = gap::sections(&current_photos)?;
        if !layout.is_empty() {
            material.push_str("\n\n本批原卷按印刷题干、七选五标题及共用选项确认的题型分界（讲解范围仍按学生原话）：\n");
            material.push_str(
                &layout
                    .iter()
                    .map(|o| {
                        format!(
                            "图{} {}：{}",
                            o.pages
                                .iter()
                                .map(i64::to_string)
                                .collect::<Vec<_>>()
                                .join("/"),
                            o.kind,
                            targets(&o.numbers)
                        )
                    })
                    .collect::<Vec<_>>()
                    .join("\n"),
            );
        }
        if !current_photos.is_empty() && !truthy(&read["writing"]) {
            let w = parts
                .iter()
                .filter(|p| p["kind"] == "text" && p["role"] != "context")
                .map(own)
                .collect::<Vec<_>>()
                .join(" ");
            let wanted = named(&w)?
                .difference(&nums(&read["skip"]))
                .map(|v| *v as i32)
                .collect::<HashSet<_>>();
            let extra = reading_print::supplement(
                self.ocr,
                &current_photos,
                &wanted,
                items(&q["cleaned_images"]),
                true,
            );
            if !extra.is_empty() {
                material.push_str("\n\n");
                material.push_str(&extra);
                material.push_str("\n按图片编号合并两次识别。同篇原文、所问题干及选项已经齐全时，context_missing 填 false。")
            }
        }
        let mut messages = vec![
            json!({"role":"system","content":CLASSIFY}),
            json!({"role":"user","content":material}),
        ];
        let (mut v, initial) = parse_raw(&chat(&messages, 120, None)?);
        if !v.is_object() {
            return Err("判型模型的返回内容不是工单对象".into());
        }
        let words = parts
            .iter()
            .filter(|p| p["kind"] != "image")
            .map(own)
            .collect::<Vec<_>>()
            .join("\n");
        let declared = field(&v["type"], "");
        let kind = route(&declared, &words, read["writing"].as_bool());
        let mut target = field(&v["targets"], "全部");
        let fallback;
        let catalog = if truthy(&q["image_catalog"]) {
            items(&q["image_catalog"])
        } else {
            fallback = parts
                .iter()
                .filter(|p| p["kind"] == "image")
                .cloned()
                .collect::<Vec<_>>();
            &fallback
        };
        let mut scope = match s(&v["scope"]) {
            "new" => "new",
            "all_batch" => "all_batch",
            "remaining_batch" => "remaining_batch",
            _ => "specific",
        };
        let prev = &q["context_plan"];
        let resend = &q["resend"];
        if truthy(&q["cleaned_images"]) && batch(s(&prev["scope"])) {
            scope = s(&prev["scope"])
        }
        if truthy(&resend["whole"]) && scope != "specific" && words.trim().is_empty() {
            scope = "specific"
        }
        let mut available = catalog
            .iter()
            .filter_map(|p| p["question_id"].as_i64())
            .collect::<BTreeSet<_>>();
        if is_writing(kind) {
            available.extend(items(&q["history"]).iter().filter_map(|h| h["id"].as_i64()))
        }
        let valid = |v: &Value| {
            items(v)
                .iter()
                .filter_map(Value::as_i64)
                .filter(|i| available.contains(i))
                .collect::<BTreeSet<_>>()
        };
        let mut sources = valid(&v["source_question_ids"]);
        let continuing = if truthy(resend) {
            None
        } else {
            photo::followup_batch(q)
        };
        if continuing.is_some() && matches!(scope, "new" | "specific") {
            scope = "all_batch"
        }
        if batch(scope) {
            messages.push(json!({"role":"assistant","content":initial}));
            messages.push(json!({"role":"user","content":REVIEW}));
            let revised: Value =
                serde_json::from_str(&chat(&messages, 180, Some("batch_plan_review"))?)
                    .map_err(|e| e.to_string())?;
            if revised["tasks"].is_array() && truthy(&revised["tasks"]) {
                v["tasks"] = revised["tasks"].clone();
                sources = valid(&revised["source_question_ids"]);
                v["coverage"] = revised
                    .get("coverage")
                    .cloned()
                    .unwrap_or_else(|| json!([]));
            }
        }
        let mut tasks = clean_tasks(&v["tasks"], kind, &target, read["writing"].as_bool());
        for t in &mut tasks {
            if let Some(ns) = t["images"].as_array_mut() {
                ns.retain(|n| {
                    n.as_u64()
                        .is_some_and(|n| n > 0 && n <= catalog.len() as u64)
                });
            }
        }
        let mut plain = vec![];
        let mut quotes = vec![];
        for p in parts.iter().filter(|p| p["kind"] == "text") {
            if quoted_text(s(&p["text"])).map_err(|e| e.to_string())? {
                quotes.push(s(&p["text"]))
            } else {
                plain.push(own(p))
            }
        }
        let plain = plain.join(" ");
        tasks = exclude_quoted(tasks, &plain, &quotes.join(" "))?;
        prior_tasks(q, &mut tasks)?;
        tasks = quoted::rules(q, tasks)?
            .iter()
            .map(|t| quoted::reading(q, t))
            .collect::<Result<_, _>>()?;
        if let Some(id) = continuing
            && scope == "all_batch"
        {
            tasks = photo::bind_marked_tasks(q, &tasks, &BTreeSet::new(), Some(id));
            sources.insert(id);
        }
        let associate = |ids: &BTreeSet<i64>| {
            catalog
                .iter()
                .filter(|p| p["image_number"].as_i64().is_some_and(|n| ids.contains(&n)))
                .filter_map(|p| p["question_id"].as_i64())
                .collect::<BTreeSet<_>>()
        };
        let mut selected_ids = selected(&tasks);
        sources.extend(associate(&selected_ids));
        if batch(scope) && truthy(&q["cleaned_images"]) {
            sources.extend(valid(&prev["source_question_ids"]));
        }
        binding::bind_writing_tasks(
            q,
            &mut tasks,
            scope,
            &sources.iter().copied().collect::<Vec<_>>(),
            |q| writing::request_parts(q).into_iter().cloned().collect(),
        );
        for t in &mut tasks {
            if answer_vision::writing::followup::restore(q,t) && scope=="new" {scope="specific";}
        }
        if tasks.iter().any(|t| t.get("writing_history").is_some()) {
            selected_ids = selected(&tasks);
            if tasks.iter().all(|t| t.get("writing_history").is_some()) {
                sources = tasks
                    .iter()
                    .flat_map(|t| items(&t["writing_history"]))
                    .filter_map(Value::as_i64)
                    .collect();
                sources.extend(q["id"].as_i64())
            }
        }
        if batch(scope) {
            let mut coverage = items(&v["coverage"])
                .iter()
                .filter(|p| p.is_object())
                .cloned()
                .collect::<Vec<_>>();
            for p in catalog {
                let n = &p["image_number"];
                if !p["question_id"]
                    .as_i64()
                    .is_some_and(|id| sources.contains(&id))
                    || n.as_i64().is_some_and(|v| selected_ids.contains(&v))
                {
                    continue;
                }
                if truthy(&p["crop_source_id"])
                    && catalog.iter().any(|src| {
                        src["id"] == p["crop_source_id"]
                            && src["image_number"]
                                .as_i64()
                                .is_some_and(|n| selected_ids.contains(&n))
                    })
                {
                    continue;
                }
                let entry = coverage.iter().find(|c| c["image"] == *n);
                if entry.is_some_and(|e| {
                    s(&e["note"]).contains("重复") || s(&e["note"]).contains("重发")
                }) {
                    continue;
                }
                tasks.push(json!({"type":kind,"material":format!("图片{n}中尚未覆盖的材料"),"targets":"全部可见题","images":[n],"focus":"整批覆盖检查发现此图未分配任务，请覆盖图中材料；题面确实缺失时明确请学生补全，不能编造。"}));
                if entry.is_none() {
                    coverage.push(json!({"image":n,"materials":[],"note":"规划遗漏图片，已追加逐图讲解任务；未识别内容须说明缺口。"}))
                }
            }
            v["coverage"] = coverage.into();
            target = if scope == "all_batch" {
                "整批全部题"
            } else {
                "整批尚未讲解题"
            }
            .into();
        }
        let mut current = catalog
            .iter()
            .filter(|p| p["question_id"] == q["id"])
            .filter_map(|p| p["image_number"].as_i64())
            .filter(|n| *n != 0)
            .collect::<Vec<_>>();
        current.sort_unstable();
        let (mut asked, settled) = if truthy(read) {
            (
                nums(&read["explain"]),
                nums(&read["skip"])
                    .difference(&nums(&read["scoped_skip"]["numbers"]))
                    .copied()
                    .collect::<BTreeSet<_>>(),
            )
        } else {
            let settled = settled_numbers(&plain).map_err(|e| e.to_string())?;
            (
                named(&plain)?.difference(&settled).copied().collect(),
                settled,
            )
        };
        if truthy(resend) {
            asked.extend(nums(&resend["numbers"]))
        }
        let skipped = settled.difference(&asked).copied().collect();
        tasks = drop_numbers(&tasks, &skipped)?;
        if truthy(&resend["whole"]) {
            tasks = drop_numbers(
                &tasks,
                &nums(&resend["delivered"])
                    .difference(&asked)
                    .copied()
                    .collect(),
            )?;
            if words.trim().is_empty() {
                let subset = tasks
                    .iter()
                    .filter(|t| {
                        items(&t["images"])
                            .iter()
                            .any(|v| v.as_i64().is_some_and(|n| current.contains(&n)))
                    })
                    .cloned()
                    .collect::<Vec<_>>();
                if !subset.is_empty() {
                    tasks = subset
                }
            }
        }
        tasks = if !layout.is_empty() && selected(&tasks).iter().all(|n| current.contains(n)) {
            gap::place(&tasks, &asked, &layout)
        } else {
            place_numbers(&tasks, &asked, &current)?
        };
        if !batch(scope) && !truthy(resend) {
            tasks = photo::bind_photo_requests(q, &tasks, &mut Vec::new());
            photo_fragments::bind_cloze_pages(q, &mut tasks, |t| {
                named(t)
                    .unwrap_or_default()
                    .into_iter()
                    .map(|n| n as i32)
                    .collect()
            });
            let skipped = skipped.into_iter().map(i64::from).collect();
            let numbered = photo::numbered_photo_tasks(q, &tasks, &skipped);
            let explicit = numbered.is_some();
            let marked =
                numbered.unwrap_or_else(|| photo::bind_marked_tasks(q, &tasks, &skipped, None));
            let marked = photo::restrict_named_tasks(&marked, &photo::named_only_numbers(q));
            if explicit || marked != tasks {
                tasks = marked;
                target = named_targets(&tasks)?;
            }
            sources.extend(associate(&selected(&tasks)));
        }
        if truthy(resend) {
            ensure_numbers(
                &mut tasks,
                &nums(&resend["numbers"]),
                s(&resend["kind"]),
                &current,
            )?
        }
        tasks = tasks
            .iter()
            .map(|t| printed_choices::bind_gap_options(q, t))
            .collect();
        if !batch(scope) && !truthy(resend) {
            let revised = photo::respect_numbered_questions(q, &tasks, self.verified);
            if revised != tasks {
                tasks = revised;
                target = named_targets(&tasks)?;
            }
        }
        let kind = tasks.first().map_or(kind, |t| s(&t["type"]));
        let missing = !is_writing(kind)
            && kind != "客观题方法"
            && context_missing(q, truthy(&v["context_missing"]));
        let needs = matches!(q["intent"]["category"].as_u64(), Some(1..=6))
            || v.get("needs_answer").is_none_or(truthy);
        Ok(
            json!({"needs_answer":needs,"type":kind,"targets":target,"reason":field(&v["reason"],""),"context_missing":missing,"tasks":tasks,
            "context_plan":{"scope":scope,"source_question_ids":sources,"coverage":v.get("coverage").cloned().unwrap_or_else(||json!([]))}}),
        )
    }
}
