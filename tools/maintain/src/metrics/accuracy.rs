use super::*;
const FIELDS: [(&str, &str); 4] = [
    ("original_match_ok", "original_match_accuracy"),
    ("ocr_ok", "recognition_accuracy"),
    ("final_answer_ok", "final_answer_accuracy"),
    ("explanation_ok", "explanation_accuracy"),
];
pub(super) fn reviews(path: Option<&Path>) -> Result<Vec<Value>> {
    let Some(path) = path else {
        return Ok(vec![]);
    };
    let bytes = fs::read_to_string(path)
        .with_context(|| format!("独立验收样本文件不存在或无法读取: {}", path.display()))?;
    let text = bytes.trim_start_matches('\u{feff}');
    let mut results = vec![];
    if path
        .extension()
        .is_some_and(|s| s.eq_ignore_ascii_case("csv"))
    {
        let mut reader = csv::ReaderBuilder::new()
            .flexible(true)
            .from_reader(text.as_bytes());
        let names = reader.headers()?.clone();
        for values in reader.records() {
            let values = values?;
            let mut item = Value::Object(
                names
                    .iter()
                    .zip(values.iter())
                    .map(|(k, v)| (k.into(), json!(v)))
                    .collect(),
            );
            for (k, _) in FIELDS {
                let s = string(&item, k, "").trim().to_lowercase();
                item[k] = if s.is_empty() {
                    Value::Null
                } else {
                    json!(matches!(s.as_str(), "1" | "true" | "yes" | "ok" | "是"))
                };
            }
            results.push(item);
        }
    } else {
        for line in text.lines().filter(|s| !s.trim().is_empty()) {
            let row: Value = serde_json::from_str(line)?;
            if row.is_object() {
                results.push(row);
            }
        }
    }
    Ok(results)
}
pub(super) fn accuracy(reviews: &[Value], completed: &BTreeSet<i64>, questions: &[Value]) -> Value {
    let mut checks = 0;
    let mut clean = 0;
    let mut kinds = BTreeMap::new();
    for q in questions {
        let id = integer(&q["id"]);
        kinds.insert(id, string(q, "kind", "未知题型"));
        if completed.contains(&id) {
            let note = string(q, "check_note", "").trim();
            if !note.is_empty() {
                checks += 1;
                clean += i64::from(note.contains("相符") && !note.contains("需核对"));
            }
        }
    }
    let mut counts = BTreeMap::<String, (i64, i64)>::new();
    let mut subs = [(0, 0); 4];
    let mut errors = json!({});
    let (mut reviewed, mut correct) = (0, 0);
    for s in reviews {
        let verdict = match &s["verdict"] {
            Value::Bool(b) => b.to_string(),
            v => v.as_str().unwrap_or("").trim().to_lowercase(),
        };
        let ok = match verdict.as_str() {
            "correct" | "pass" | "true" => true,
            "incorrect" | "fail" | "false" => false,
            _ => continue,
        };
        reviewed += 1;
        correct += i64::from(ok);
        if !ok {
            let k = string(s, "error_category", "unspecified").trim();
            inc(&mut errors, if k.is_empty() { "unspecified" } else { k }, 1);
        }
        let mut kind = string(s, "question_type", "").trim();
        if kind.is_empty() {
            kind = s
                .get("question_id")
                .and_then(num)
                .and_then(|i| kinds.get(&(i as i64)))
                .copied()
                .unwrap_or("未知题型");
        }
        let n = counts.entry(kind.into()).or_default();
        n.0 += i64::from(ok);
        n.1 += 1;
        for (i, (k, _)) in FIELDS.iter().enumerate() {
            if let Some(v) = s[k].as_bool() {
                subs[i].1 += 1;
                subs[i].0 += i64::from(v);
            }
        }
    }
    let mut by_type = json!({});
    for (k, (ok, n)) in counts {
        by_type[k] = json!({"correct":ok,"reviewed":n,"rate":ratio(ok,n)});
    }
    let mut parts = json!({});
    for (i, (_, k)) in FIELDS.iter().enumerate() {
        parts[k] = ratio(subs[i].0, subs[i].1);
    }
    let mut r = json!({"status":if reviewed>0{"measured"}else{"unknown"},"rate":ratio(correct,reviewed),"reviewed_tickets":reviewed,"confirmed_correct":correct,"sampling_coverage":ratio(reviewed,completed.len() as i64),"by_question_type":by_type,"sub_metrics":parts,"error_cause_distribution":errors,"auxiliary_model_self_check":{"warning":"模型自检/核对信号仅作工程参考，严禁视作真实答疑正确率","tickets_with_check_note":checks,"tickets_with_clean_check_note":clean}});
    if reviews.is_empty() {
        r["reason"] = json!("缺少独立标答或人工抽检记录；禁止将模型自检通过率充当真实答疑正确率");
    }
    r
}
