use super::*;
use std::collections::BTreeSet;

pub(super) fn usage(
    dir: &Path,
    since: Option<Moment>,
    until: Option<Moment>,
) -> Result<(Vec<Value>, Vec<String>)> {
    let mut files = vec![];
    if dir.is_dir() {
        for f in fs::read_dir(dir)? {
            let path = f?.path();
            let name = path.file_name().unwrap_or_default().to_string_lossy();
            if path.is_file() && name.starts_with("usage-") && name.ends_with(".jsonl") {
                files.push(name.into_owned());
            }
        }
    }
    files.sort();
    let mut rows = vec![];
    for name in &files {
        let bytes = fs::read(dir.join(name))?;
        for line in String::from_utf8_lossy(&bytes).lines() {
            let Ok(row) = serde_json::from_str::<Value>(line.trim()) else {
                continue;
            };
            if !row.is_object() {
                continue;
            }
            if let Some(t) = row["at"].as_f64()
                && (since.is_some_and(|v| t < v.timestamp_micros() as f64 / 1e6)
                    || until.is_some_and(|v| t > v.timestamp_micros() as f64 / 1e6))
            {
                continue;
            }
            rows.push(row);
        }
    }
    Ok((rows, files))
}
pub(super) fn cost(
    rows: &[Value],
    files: &[String],
    completed: usize,
    failed: &BTreeSet<i64>,
    pricing: &Value,
) -> Value {
    let mut basis = if pricing.is_object() {
        string(pricing, "billing_basis", "estimated")
    } else {
        "unknown_price"
    };
    let mut result = json!({"usage_files_found":files,"billing_basis":"unknown_price","currency":pricing["currency"],"completed_tickets":completed,
        "avg_direct_cost_per_completed_ticket":null,"total_direct_cost":null,"cloud_calls":0,
        "tokens":{"prompt":0,"hit":0,"miss":0,"output":0,"reasoning":0},"prompt_cache_hit_rate":null,"by_provider_model":{},"third_party_services":{},
        "retry_consumption":{"calls":0,"direct_cost":null},"failed_ticket_consumption":{"calls":0,"direct_cost":null},"local_inference":{"note":"本地推理不计入云端直接账单","calls":0,"models":{}}});
    if rows.is_empty() {
        result["status"] = json!("unknown");
        result["reason"] = json!(if files.is_empty() {
            "数据目录中未找到统计周期内的 usage-*.jsonl 用量记录"
        } else {
            "统计周期内无用量记录"
        });
        return result;
    }
    result["local_inference"]["note"] = json!("本地推理资源与云端账单严格分离");
    let mut seen = BTreeSet::new();
    let mut priced = 0;
    let mut unpriced = 0;
    let (mut total, mut retry_cost, mut failed_cost) = (0.0, 0.0, 0.0);
    for row in rows {
        let provider = string(row, "provider", "unknown").to_lowercase();
        let provider = provider.as_str();
        let model = string(row, "model", "default");
        let qid = &row["question_id"];
        if ["ollama", "local", "rapidocr"].contains(&provider) {
            inc(&mut result["local_inference"], "calls", 1);
            inc(&mut result["local_inference"]["models"], model, 1);
            continue;
        }
        inc(&mut result, "cloud_calls", 1);
        let prompt = integer(&row["prompt"]);
        let hit = integer(&row["hit"]);
        let miss = match integer(&row["miss"]) {
            0 => (prompt - hit).max(0),
            n => n,
        };
        let output = integer(&row["output"]);
        let key = format!("{provider}/{model}");
        if result["by_provider_model"][&key].is_null() {
            result["by_provider_model"][&key] =
                json!({"calls":0,"prompt":0,"hit":0,"miss":0,"output":0,"reasoning":0,"cost":0.0});
        }
        for (field, n) in [
            ("prompt", prompt),
            ("hit", hit),
            ("miss", miss),
            ("output", output),
            ("reasoning", integer(&row["reasoning"])),
        ] {
            inc(&mut result["tokens"], field, n);
            inc(&mut result["by_provider_model"][&key], field, n);
        }
        inc(&mut result["by_provider_model"][&key], "calls", 1);
        let third = ["u2", "youdao", "zyb"].contains(&provider);
        if third {
            let tp = &mut result["third_party_services"][provider];
            if tp.is_null() {
                *tp = json!({"calls":0,"cost":0.0,"priced":true});
            }
            inc(tp, "calls", 1);
        }
        let pcfg = &pricing["providers"][provider];
        let price = if provider == "deepseek" {
            let rates = pcfg
                .get(model)
                .filter(|v| v.as_object().is_some_and(|o| !o.is_empty()))
                .unwrap_or(&pcfg["default"]);
            rates.is_object().then(|| {
                hit as f64 / 1e6 * num(&rates["input_cache_hit_per_1m"]).unwrap_or(0.)
                    + miss as f64 / 1e6 * num(&rates["input_cache_miss_per_1m"]).unwrap_or(0.)
                    + output as f64 / 1e6 * num(&rates["output_per_1m"]).unwrap_or(0.)
            })
        } else {
            num(&pcfg["per_call"])
        };
        let retry = !qid.is_null()
            && !seen.insert((
                qid.to_string(),
                provider.to_owned(),
                string(row, "purpose", "other").to_owned(),
            ));
        let is_failed = qid.as_i64().is_some_and(|n| failed.contains(&n));
        if retry {
            inc(&mut result["retry_consumption"], "calls", 1);
        }
        if is_failed {
            inc(&mut result["failed_ticket_consumption"], "calls", 1);
        }
        if let Some(price) = price {
            priced += 1;
            total += price;
            let slot = &mut result["by_provider_model"][&key];
            slot["cost"] = json!(round(num(&slot["cost"]).unwrap_or(0.) + price, 6));
            if third {
                let tp = &mut result["third_party_services"][provider];
                tp["cost"] = json!(round(num(&tp["cost"]).unwrap_or(0.) + price, 6));
            }
            if retry {
                retry_cost += price;
            }
            if is_failed {
                failed_cost += price;
            }
        } else {
            unpriced += 1;
            if third {
                result["third_party_services"][provider]["priced"] = json!(false);
            }
        }
    }
    if priced == 0 {
        basis = "unknown_price";
    } else {
        if unpriced > 0 && basis == "actual_billed" {
            basis = "partial_actual_with_unknown_price";
        }
        if completed > 0 {
            result["avg_direct_cost_per_completed_ticket"] =
                json!(round(total / completed as f64, 6));
        }
        result["total_direct_cost"] = json!(round(total, 6));
        result["retry_consumption"]["direct_cost"] = json!(round(retry_cost, 6));
        result["failed_ticket_consumption"]["direct_cost"] = json!(round(failed_cost, 6));
    }
    result["billing_basis"] = json!(basis);
    result["unpriced_cloud_calls"] = json!(unpriced);
    result["status"] = json!(if priced > 0 {
        "measured"
    } else {
        "usage_only_no_price"
    });
    result["prompt_cache_hit_rate"] = ratio(
        integer(&result["tokens"]["hit"]),
        integer(&result["tokens"]["prompt"]),
    );
    result
}
