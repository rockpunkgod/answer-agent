use super::*;
use fancy_regex::Regex as Fancy;
use std::collections::BTreeMap;

static CONNECT: LazyLock<Fancy> = LazyLock::new(|| {
    Fancy::new(r"(?i)(?<![a-z])(?:which|who|whom|whose|that|what|where|when|whether|if)(?![a-z])")
        .unwrap()
});
static TERM: LazyLock<Regex> = LazyLock::new(|| Regex::new("从句|谓语|主语|宾语|先行词").unwrap());
static RULE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("都|一般|是不是|是否|一定|也要|也需|必须|需要|要有").unwrap());
static THIS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new("这(?:一)?(?:空|题|句)|这里|为什么选|为什么填|为何选|那一空").unwrap()
});
static CLAUSES: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[？?！!。；;\n]+|(?:另外|顺便|还想问|还有个问题)").unwrap());
static HOW: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"\A(?:那|它|这个|具体|到底|究竟|应该|该|要)*(?:怎么|咋|如何)(?:使用|用)[呢呀啊吗嘛]?\z",
    )
    .unwrap()
});
static WRITING_ASK: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"怎么|如何|请教|帮我|请问").unwrap());
static PRINTED: LazyLock<Fancy> =
    LazyLock::new(|| Fancy::new(r"(?<![\d.])(\d{1,3})\s*(?:题|选\s*[A-G](?![a-zA-Z]))").unwrap());
static SPECIFIC: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"[A-Da-d]\s*篇|(?:这|此|该|本)(?:一)?篇|(?:[这本该]道|[这本该]一)题|第\s*\d{1,3}\s*[题空]|\d{1,3}\s*题").unwrap()
});
static LIST: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\A[\d\s,，、–—-]+\z").unwrap());
pub fn review_kind(t: &Value) -> &str {
    let kind = s(&t["type"]);
    if kind != "客观题方法" {
        return kind;
    }
    let topic = format!(
        "{} {} {}",
        field(&t["material"], ""),
        field(&t["focus"], ""),
        field(&t["targets"], "")
    );
    if !SPECIFIC.is_match(&topic) && !LIST.is_match(&field(&t["targets"], "")) {
        ""
    } else if topic.contains("七选五") || topic.contains("七选5") {
        "七选五"
    } else if topic.contains("完形") {
        "完形填空"
    } else {
        "阅读理解"
    }
}
fn covered(words: &str, ts: &[Value]) -> Result<bool, String> {
    if CONNECT.is_match(words).map_err(|e| e.to_string())? || TERM.is_match(words) {
        return Ok(false);
    }
    let clauses = CLAUSES
        .split(words)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>();
    Ok(ts
        .iter()
        .filter(|t| t["type"] == "客观题方法" && !truthy(&t["quoted_rule"]))
        .any(|t| {
            let n = s(&t["material"])
                .split(['（', '(', '：', ':'])
                .next()
                .unwrap_or("")
                .trim_matches([' ', '《', '》', '“', '”']);
            !n.is_empty()
                && clauses.first().is_some_and(|v| v.contains(n))
                && clauses
                    .iter()
                    .skip(1)
                    .all(|v| v.contains(n) || HOW.is_match(v))
        }))
}
pub fn rules(q: &Value, mut tasks: Vec<Value>) -> Result<Vec<Value>, String> {
    let parts = items(&q["parts"])
        .iter()
        .filter(|p| p["role"] != "context")
        .collect::<Vec<_>>();
    if truthy(&q["context_plan"]["manual_kind"]) || parts.iter().any(|p| p["kind"] == "image") {
        return Ok(tasks);
    }
    let own = parts
        .iter()
        .map(|p| s(p.get("student_text").unwrap_or(&p["text"])))
        .collect::<Vec<_>>()
        .join(" ");
    let role = if truthy(&q["reading"]) {
        &q["reading"]["part_roles"]
    } else {
        &q["intent"]["reading"]["part_roles"]
    };
    let mut changed = false;
    for p in &parts {
        let words = s(&p["student_text"]);
        let quote = &p["quoted"];
        if !truthy(quote) || !named(words)?.is_empty() {
            continue;
        }
        let r = role.get(p["id"].to_string()).and_then(Value::as_str);
        let saved = tasks.iter().any(|t| t["quoted_rule"] == p["id"]);
        if (r == Some("general_rule") || saved) && covered(words, &tasks)? {
            if saved {
                tasks.retain(|t| t["quoted_rule"] != p["id"]);
                changed = true;
            }
            continue;
        }
        let word = CONNECT
            .find(words)
            .map_err(|e| e.to_string())?
            .map(|m| m.as_str().to_lowercase());
        if r.is_some_and(|v| v != "general_rule")
            || r.is_none()
                && (word.is_none()
                    || THIS.is_match(words)
                    || !TERM.is_match(words)
                    || !RULE.is_match(words))
        {
            continue;
        }
        let sources = named(s(&quote["text"]))?
            .difference(&named(&own)?)
            .copied()
            .collect::<BTreeSet<_>>();
        let mut kept = vec![];
        for t in tasks {
            let ns = named(&field(&t["targets"], ""))?;
            let topic = format!("{}{}", s(&t["material"]), s(&t["focus"]));
            if t["quoted_rule"] == p["id"]
                || matches!(s(&t["type"]), "语法填空" | "其他英语问题")
                    && (!ns.is_empty() && ns.is_subset(&sources)
                        || ns.is_empty()
                            && (topic == words
                                || word.as_ref().is_some_and(|w| {
                                    topic.to_lowercase().contains(w) && TERM.is_match(&topic)
                                })))
            {
                continue;
            }
            kept.push(t)
        }
        kept.push(json!({"type":"其他英语问题","material":words,"focus":words,"targets":"全部","images":[],"quoted_rule":p["id"]}));
        tasks = kept;
        changed = true;
    }
    if changed || truthy(role) && parts.iter().any(|p| truthy(&p["quoted"])) {
        for p in parts
            .into_iter()
            .filter(|p| p["kind"] == "text" && !truthy(&p["quoted"]))
        {
            let words = s(&p["text"]);
            let r = role.get(p["id"].to_string()).and_then(Value::as_str);
            let mut kind = route("其他英语问题", words, None);
            if r == Some("writing") && !is_writing(kind) {
                kind = "作文其他"
            }
            if r != Some("writing")
                && !(r.is_none() && is_writing(kind) && WRITING_ASK.is_match(words))
            {
                continue;
            }
            let slots = tasks
                .iter()
                .enumerate()
                .filter(|(_, t)| is_writing(s(&t["type"])))
                .map(|(i, _)| i)
                .collect::<Vec<_>>();
            if slots.is_empty() {
                tasks.insert(0,json!({"type":kind,"material":words,"focus":words,"targets":"全部","images":[]}));
            } else if let [i] = slots.as_slice()
                && kind == "作文其他"
                && !truthy(&tasks[*i]["images"])
                && !truthy(&q["history"])
                && !truthy(&q["image_catalog"])
            {
                for (key, v) in [("type", kind), ("material", words), ("focus", words)] {
                    tasks[*i][key] = v.into();
                }
            }
        }
    }
    Ok(tasks)
}

pub fn resolve(q: &Value, tasks: Vec<Value>) -> Result<Vec<Value>, String> {
    let mut tasks = rules(q, tasks)?
        .iter()
        .map(|task| reading(q, task))
        .collect::<Result<Vec<_>, _>>()?;
    if truthy(&q["context_plan"]["manual_kind"]) {
        return Ok(tasks);
    }
    static PARAGRAPH_ROLE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"段落.{0,6}作用|各段.{0,6}作用|段意.{0,6}概括").unwrap());
    static WRITING: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"作文|续写|应用文|写作|写一段|写一篇|范文|描写|素材|语料").unwrap()
    });
    let linked = tasks
        .iter()
        .enumerate()
        .filter(|(_, t)| t["type"] == "阅读理解" && truthy(&t["quoted_reading"]))
        .map(|(i, _)| i)
        .collect::<Vec<_>>();
    if let [index] = linked.as_slice() {
        let parts = items(&q["parts"])
            .iter()
            .filter(|p| p["role"] != "context" && p["kind"] == "text")
            .map(|p| s(p.get("student_text").unwrap_or(&p["text"])))
            .collect::<Vec<_>>();
        if parts.iter().any(|p| PARAGRAPH_ROLE.is_match(p))
            && !parts.iter().any(|p| WRITING.is_match(p))
        {
            let mut focus = s(&tasks[*index]["focus"]).to_owned();
            for part in parts.iter().filter(|p| PARAGRAPH_ROLE.is_match(p)) {
                if !focus.contains(*part) {
                    if !focus.is_empty() {
                        focus.push('\n');
                    }
                    focus.push_str(part);
                }
            }
            tasks[*index]["focus"] = focus.into();
            tasks.retain(|task| {
                task["type"] != "作文其他"
                    || truthy(&task["images"])
                    || ![s(&task["focus"]), s(&task["material"])]
                        .iter()
                        .any(|value| PARAGRAPH_ROLE.is_match(value))
            });
        }
    }
    Ok(tasks)
}

#[cfg(test)]
mod followup_tests {
    use super::*;

    #[test]
    fn paragraph_followup_stays_with_linked_reading() {
        let q = json!({"parts":[{"kind":"text","student_text":"还有段落的作用大概分析成什么样"}]});
        let reading = json!({"type":"阅读理解","targets":"4","images":[1],"quoted_reading":334,"focus":"概括思路"});
        let stray = json!({"type":"作文其他","images":[],"focus":"段落的作用"});
        let tasks = resolve(&q, vec![stray.clone(), reading.clone()]).unwrap();
        assert_eq!(tasks.len(), 1);
        assert_eq!(tasks[0]["images"], reading["images"]);
        assert!(s(&tasks[0]["focus"]).contains("段落的作用大概分析成什么样"));

        let mixed = json!({"parts":[
            {"kind":"text","student_text":"还有段落的作用大概分析成什么样"},
            {"kind":"text","student_text":"另外帮我看下作文"}
        ]});
        assert_eq!(resolve(&mixed, vec![stray, reading]).unwrap().len(), 2);
    }
}
fn printed(text: &str) -> Result<BTreeSet<u32>, String> {
    PRINTED
        .captures_iter(text)
        .map(|m| {
            m.map_err(|e| e.to_string()).and_then(|m| {
                m[1].parse()
                    .map_err(|e: std::num::ParseIntError| e.to_string())
            })
        })
        .collect()
}
pub fn reading(q: &Value, task: &Value) -> Result<Value, String> {
    let parts = items(&q["parts"])
        .iter()
        .filter(|p| p["role"] != "context")
        .collect::<Vec<_>>();
    if truthy(&task["quoted_rule"])
        || !matches!(s(&task["type"]), "阅读理解" | "客观题方法" | "其他英语问题")
        || parts.iter().any(|p| p["kind"] == "image")
    {
        return Ok(task.clone());
    }
    let asked = named(&field(&task["targets"], ""))?;
    let catalog = items(&q["image_catalog"]);
    let mut found = BTreeMap::new();
    for p in parts {
        let quote = &p["quoted"];
        if quote["source"] != "answer" {
            continue;
        }
        let Some(source) = items(&q["history"])
            .iter()
            .find(|h| h["id"] == quote["question_id"])
        else {
            continue;
        };
        let (Ok(plan), Ok(context)) = (
            serde_json::from_str::<Value>(s(&source["plan"])),
            serde_json::from_str::<Value>(s(&source["context_plan"])),
        ) else {
            continue;
        };
        let own = printed(s(&p["student_text"]))?;
        let mentioned = printed(s(&quote["text"]))?;
        if mentioned.is_empty()
            || !asked.is_empty() && asked.is_disjoint(&mentioned)
            || !own.is_empty() && own.is_disjoint(&mentioned)
        {
            continue;
        }
        for t in items(&plan) {
            if !t.is_object() || review_kind(t) != "阅读理解" {
                continue;
            }
            let targets = named(&field(&t["targets"], ""))?;
            if targets.is_empty() && items(&plan).len() != 1
                || !targets.is_empty()
                    && [&asked, &own, &mentioned]
                        .iter()
                        .any(|ns| !ns.is_subset(&targets))
            {
                continue;
            }
            let ids = items(&context["catalog_ids"]);
            let Some(images) = items(&t["images"])
                .iter()
                .map(|v| {
                    v.as_u64()
                        .and_then(|n| n.checked_sub(1))
                        .and_then(|n| ids.get(n as usize))
                        .and_then(|id| catalog.iter().rev().find(|p| p["id"] == *id))
                        .and_then(|p| p["image_number"].as_i64())
                })
                .collect::<Option<Vec<_>>>()
            else {
                continue;
            };
            if images.is_empty()
                || truthy(&task["images"])
                    && !items(&task["images"])
                        .iter()
                        .any(|n| n.as_i64().is_some_and(|i| images.contains(&i)))
            {
                continue;
            }
            found
                .entry((
                    source["id"].as_i64(),
                    s(&t["material"]).to_owned(),
                    images,
                    mentioned.clone(),
                ))
                .or_insert_with(|| (t["reading_genre"].clone(), Vec::new()))
                .1
                .push(p["id"].clone());
        }
    }
    if found.len() != 1 {
        return Ok(task.clone());
    }
    let ((id, material, images, ns), (saved, linked)) = found.pop_first().unwrap();
    let mut out = task.clone();
    out["type"] = "阅读理解".into();
    out["material"] = material.into();
    out["images"] = json!(images);
    out["reading_genre"] = field(&saved, s(&task["reading_genre"])).into();
    if asked.is_empty() {
        out["targets"] = targets(&ns).into();
    }
    out["quoted_reading"] = json!(id);
    out["quoted_messages"] = linked.into();
    Ok(out)
}
