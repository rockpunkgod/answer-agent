//! Parse independent U2 readings and reconcile the two overlapping halves of a worksheet.
use crate::checked_papers::{extend, rows, text, truthy};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    sync::LazyLock,
};

static HEADING: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[（(]\s*([一二三四五六七八九十\d]+)\s*[)）]").unwrap());
static TITLE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"^[（(]\s*[一二三四五六七八九十\d]+\s*[)）]|\d{4}年|语法填空|完形填空|阅读理解|七选五",
    )
    .unwrap()
});
static CJK: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[（(]?[\u{3400}-\u{9fff}]{1,8}[）)]?$").unwrap());
static MIXED: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"黑蓝|蓝黑|黑笔.{0,10}蓝笔|蓝笔.{0,10}黑笔").unwrap());
static CHOSE_BLUE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:取|以)蓝(?:色|笔).{0,5}(?:最终|为准)|(?:原选|原答案|先后|作者).{0,5}(?:无法确定|分不清)").unwrap()
});
static NUMBERS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"第?\s*(\d+(?:\s*[、,，和及]\s*\d+)*)\s*[题空]").unwrap());
static DIGITS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\d+").unwrap());
static REFERENCES: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?-u:\b)R([0-9]+)(?-u:\b)").unwrap());
static GLOSS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("正文|行间|夹行|词义|释义|译注").unwrap());
static GUESS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("推断|推测|猜测|未见题号|未看到题号").unwrap());
static MARK_ID: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[Rr]?\s*(\d+)$").unwrap());
fn key(s: &str) -> String {
    s.to_lowercase()
        .replace('ß', "ss")
        .chars()
        .filter(|c| c.is_alphanumeric() || *c == '_')
        .collect()
}
fn heading(s: &str) -> Option<&str> {
    HEADING
        .captures(s)
        .and_then(|m| m.get(1))
        .map(|v| v.as_str())
}
fn capped(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}
fn letters(s: &str) -> String {
    s.to_lowercase()
        .replace('ß', "ss")
        .chars()
        .filter(char::is_ascii_lowercase)
        .collect()
}
fn option(s: &str) -> bool {
    matches!(s, "A" | "B" | "C" | "D" | "E" | "F" | "G")
}
fn objective(s: &str) -> bool {
    matches!(s, "阅读理解" | "七选五" | "完形填空")
}
fn rnum(r: &Value) -> &str {
    text(&r["number"])
}
fn items(g: &Value) -> &[Value] {
    rows(&g["items"])
}
fn string(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::String(t) => t.clone(),
        _ => v.to_string(),
    }
}
fn fallback_string(v: &Value) -> String {
    if truthy(v) { string(v) } else { String::new() }
}
fn numeric(s: &str) -> String {
    DIGITS.find_iter(s).map(|v| v.as_str()).collect()
}

pub fn response_json(content: &str) -> Result<Value, &'static str> {
    let cleaned = content
        .replace("\x60\x60\x60json", "")
        .replace("\x60\x60\x60", "");
    let start = cleaned.find('{').ok_or("U2_INVALID_JSON")?;
    if cleaned.trim_start().starts_with('[') {
        return Err("U2_INVALID_JSON");
    }
    let mut input = &cleaned[start..];
    let mut result: Option<Value> = None;
    while input.starts_with('{') {
        let mut d = serde_json::Deserializer::from_str(input).into_iter::<Value>();
        let value = d.next().and_then(Result::ok).ok_or("U2_INVALID_JSON")?;
        if result.as_ref().is_some_and(|v| *v != value) {
            return Err("U2_INVALID_JSON");
        }
        result = Some(value);
        input = input[d.byte_offset()..].trim_start();
    }
    if input.starts_with(['[', ']', '}', ',']) {
        return Err("U2_INVALID_JSON");
    }
    result.ok_or("U2_INVALID_JSON")
}

pub fn parse(content: &str) -> Result<Value, &'static str> {
    let value = response_json(content)?;
    let source = value["materials"]
        .as_array()
        .ok_or("U2_INVALID_MATERIALS")?;
    let mut materials = Vec::new();
    for group in source {
        let records = group["items"].as_array().ok_or("U2_INVALID_MATERIALS")?;
        let mut normalized = Vec::new();
        for record in records {
            let map = record.as_object().ok_or("U2_INVALID_ITEMS")?;
            if fallback_string(&record["number"]).trim().is_empty() {
                return Err("U2_INVALID_ITEMS");
            }
            let mut row = json!({});
            for (k, v) in map {
                let s = if v.is_null() {
                    String::new()
                } else {
                    string(v)
                };
                row[k] = capped(s.trim(), 80).into();
            }
            let digits = numeric(rnum(&row));
            if !digits.is_empty() {
                row["number"] = digits.into();
            }
            normalized.push(row);
        }
        materials.push(json!({"material":capped(fallback_string(&group["material"]).trim(),120),"type":capped(fallback_string(&group["type"]).trim(),20),"items":normalized}));
    }
    Ok(json!({"materials":materials,"note":capped(fallback_string(&value["note"]).trim(),300)}))
}

pub fn visible_marks(values: &[Value], ids: &HashSet<usize>) -> Vec<Value> {
    values
        .iter()
        .filter_map(|v| {
            let i = MARK_ID
                .captures(fallback_string(&v["id"]).trim())?
                .get(1)?
                .as_str()
                .parse::<usize>()
                .ok()?;
            let number = numeric(&fallback_string(&v["number"]));
            if number.is_empty() || !ids.contains(&i) {
                return None;
            }
            let mut r = v.clone();
            r["id"] = format!("R{i}").into();
            r["number"] = number.into();
            Some(r)
        })
        .collect()
}

pub fn plain_marks(look: &Value) -> Value {
    let groups:Vec<_>=rows(&look["materials"]).iter().map(|m|{
        let items:Vec<_>=items(m).iter().map(|r|json!({"number":r["number"],"red":if matches!(text(&r["mark"]),"勾"|"叉"){text(&r["mark"])}else{"无"},"correction":"","ids":[]})).collect();
        json!({"material":m["material"],"items":items})
    }).collect();
    json!({"materials":groups,"note":text(&look["note"])})
}

pub fn red_items(look: &Value) -> Value {
    let mut groups = serde_json::Map::<String, Value>::new();
    for mark in rows(&look["marks"]) {
        if !mark.is_object() {
            continue;
        }
        let n = numeric(&fallback_string(&mark["number"]));
        if n.is_empty() {
            continue;
        }
        let title = capped(fallback_string(&mark["material"]).trim(), 120);
        let group = groups
            .entry(key(&title))
            .or_insert_with(|| json!({"material":title,"items":{}}));
        let record = group["items"]
            .as_object_mut()
            .unwrap()
            .entry(&n)
            .or_insert_with(|| json!({"number":n,"red":"无","correction":"","ids":[]}));
        let kind = text(&mark["kind"]);
        let word = capped(fallback_string(&mark["text"]).trim(), 80);
        if kind == "归属不明" {
            if record["red"] == "无" {
                record["red"] = kind.into();
            }
            continue;
        }
        if let Ok(id) = numeric(&fallback_string(&mark["id"])).parse::<i64>() {
            record["ids"].as_array_mut().unwrap().push(id.into());
        }
        match kind {
            "字" if !word.is_empty() => {
                record["red"] = "订正".into();
                record["correction"] = format!("{} {word}", text(&record["correction"]))
                    .trim()
                    .into();
            }
            "叉" if record["red"] != "订正" => record["red"] = "叉".into(),
            "勾" if matches!(text(&record["red"]), "无" | "归属不明") => {
                record["red"] = "勾".into()
            }
            _ => {}
        }
    }
    let mats:Vec<_>=groups.into_iter().map(|(_,group)|json!({"material":group["material"],"items":group["items"].as_object().unwrap().values().collect::<Vec<_>>()})).collect();
    json!({"materials":mats,"note":capped(&fallback_string(&look["note"]),300)})
}

fn printed(group: &Value, with_evidence: bool) -> HashSet<&str> {
    items(group)
        .iter()
        .filter(|r| {
            !rnum(r).is_empty()
                && rnum(r).chars().all(char::is_numeric)
                && (!with_evidence
                    || ["before", "after", "hint"]
                        .into_iter()
                        .any(|k| truthy(&r[k])))
        })
        .map(rnum)
        .collect()
}
fn partners(students: &[Value], reds: &[Value]) -> HashMap<usize, usize> {
    if students.len() == 1 && reds.len() == 1 {
        return HashMap::from([(0, 0)]);
    }
    let names = |groups: &[Value]| {
        groups
            .iter()
            .map(|m| key(text(&m["material"])))
            .collect::<Vec<_>>()
    };
    let (lhs, rhs) = (names(students), names(reds));
    let s: Vec<_> = students.iter().map(|g| printed(g, true)).collect();
    let r: Vec<_> = reds.iter().map(|g| printed(g, false)).collect();
    let strength = |i: usize, j: usize| {
        let (a, b) = (&lhs[i], &rhs[j]);
        if !a.is_empty() && a == b {
            return 4;
        }
        if a.chars().count().min(b.chars().count()) >= 12 && (a.contains(b) || b.contains(a)) {
            return 3;
        }
        if let Some(h) = heading(text(&students[i]["material"]))
            && heading(text(&reds[j]["material"])) == Some(h)
        {
            return 2;
        }
        if s.len() == r.len()
            && s[i].intersection(&r[j]).any(|n| {
                s.iter().filter(|v| v.contains(*n)).count() == 1
                    && r.iter().filter(|v| v.contains(*n)).count() == 1
            })
        {
            return 1;
        }
        0
    };
    let mut paired = HashMap::new();
    let mut taken = HashSet::new();
    for rank in (1..=4).rev() {
        let choices: Vec<_> = (0..s.len())
            .filter(|i| !paired.contains_key(i))
            .map(|i| {
                (
                    i,
                    (0..r.len())
                        .filter(|j| !taken.contains(j) && strength(i, *j) == rank)
                        .collect::<Vec<_>>(),
                )
            })
            .collect();
        for (i, js) in &choices {
            if let [j] = js.as_slice()
                && choices.iter().filter(|(_, xs)| xs.contains(j)).count() == 1
            {
                paired.insert(*i, *j);
                taken.insert(*j);
            }
        }
    }
    if s.len() == r.len() && paired.len() + 1 == s.len() {
        let i = (0..s.len()).find(|k| !paired.contains_key(k)).unwrap();
        let j = (0..r.len()).find(|k| !taken.contains(k)).unwrap();
        if !s[i].is_disjoint(&r[j]) || printed(&students[i], false).intersection(&r[j]).count() >= 2
        {
            paired.insert(i, j);
        }
    }
    paired
}

fn mixed(student: &Value) -> HashSet<(usize, String)> {
    let mut found = HashSet::new();
    for clause in text(&student["note"]).split(['；', ';', '。', '\n']) {
        if !MIXED.is_match(clause) || !CHOSE_BLUE.is_match(clause) {
            continue;
        }
        let Some(m) = NUMBERS.captures(clause) else {
            continue;
        };
        let wanted: HashSet<_> = DIGITS.find_iter(&m[1]).map(|v| v.as_str()).collect();
        let owners: Vec<_> = rows(&student["materials"])
            .iter()
            .enumerate()
            .filter(|(_, g)| wanted.is_subset(&printed(g, true)))
            .collect();
        if let [(i, _)] = owners.as_slice() {
            for n in wanted {
                found.insert((*i, n.to_owned()));
            }
        }
    }
    found
}

fn passage_gloss(r: &Value, note: &str) -> bool {
    if r["red"] != "订正" || !CJK.is_match(text(&r["correction"])) {
        return false;
    }
    note.split(['。', '；', ';', '\n']).any(|clause| {
        GLOSS.is_match(clause)
            && GUESS.is_match(clause)
            && REFERENCES
                .captures_iter(clause)
                .any(|m| rows(&r["ids"]).iter().any(|id| string(id) == m[1]))
    })
}

pub fn combine(student: &Value, red: &Value, pen: &str) -> Value {
    let students = rows(&student["materials"]);
    let reds = rows(&red["materials"]);
    let paired = partners(students, reds);
    let mixed = mixed(student);
    let mut red_by_num: HashMap<_, Vec<_>> = HashMap::new();
    let mut originals = HashMap::new();
    for (i, g) in reds.iter().enumerate() {
        for r in items(g) {
            red_by_num.entry(rnum(r)).or_default().push((i, r));
        }
    }
    for r in students.iter().flat_map(|m| items(m)) {
        *originals.entry(rnum(r)).or_insert(0) += 1;
    }
    let taken: HashSet<_> = paired.values().collect();
    let mut output = Vec::new();
    let mut warnings = Vec::new();
    for (i, g) in students.iter().enumerate() {
        let partner = paired.get(&i).map(|&j| &reds[j]);
        let title = text(&g["material"]);
        let mut marks = HashMap::new();
        for (&n, found) in &red_by_num {
            if let [(j, r)] = found.as_slice()
                && originals.get(n) == Some(&1)
                && (!taken.contains(j) || paired.get(&i) == Some(j))
            {
                marks.insert(n, *r);
            }
        }
        if let Some(m) = partner {
            for item in items(m) {
                marks.insert(rnum(item), item);
            }
        }
        let mut got = Vec::new();
        for item in items(g) {
            let n = rnum(item);
            let uncertain = mixed.contains(&(i, n.to_owned()));
            let answer = if uncertain {
                "?"
            } else {
                text(&item["student"])
            };
            if uncertain {
                warnings.push(format!(
                    "{title}第{n}题有黑蓝两种手写，原批改记录不能确定学生原选"
                ));
            }
            let m = marks.get(n).copied().unwrap_or(&Value::Null);
            let kind = m["red"].as_str().unwrap_or("无");
            let correction = text(&m["correction"]);
            let (mut mark, mut why) = match kind {
                "勾" => ("对", format!("{pen}打勾")),
                "叉" => ("错", format!("{pen}打叉")),
                "订正"
                    if !correction.is_empty()
                        && !answer.is_empty()
                        && letters(answer) == letters(correction) =>
                {
                    ("看不清", format!("{pen}写的“{correction}”和学生答案一样"))
                }
                "订正" if !correction.is_empty() => ("错", format!("{pen}订正为 {correction}")),
                "归属不明" => ("看不清", "这处批改记号对应的题号未能确认".into()),
                _ => (
                    if answer.is_empty() {
                        "未作答"
                    } else {
                        "未批改"
                    },
                    if red.is_null() {
                        "整张照片没有批改痕迹".into()
                    } else {
                        format!("附近没有{pen}批改")
                    },
                ),
            };
            if uncertain
                && (matches!(kind, "无" | "归属不明")
                    || kind == "订正" && objective(text(&g["type"])) && !option(correction))
            {
                mark = "看不清";
                why = "同一位置有黑蓝两种手写，原选和订正尚未区分".into();
            }
            let mut row = json!({"number":n,"student":answer,"mark":mark,"correction":if mark=="错"{correction}else{""},"evidence":why,"ids":rows(&m["ids"])});
            if uncertain {
                row["original_uncertain"] = true.into();
            }
            for k in ["hint", "before", "after"] {
                row[k] = text(&item[k]).into();
            }
            got.push(row);
        }
        if let Some(m) = partner
            && (reds.len() == students.len() || key(text(&m["material"])) == key(title))
        {
            for r in items(m) {
                let n = rnum(r);
                let kind = text(&r["red"]);
                if originals.contains_key(n) || !matches!(kind, "勾" | "叉" | "订正") {
                    continue;
                }
                if passage_gloss(r, text(&red["note"])) {
                    warnings.push(format!(
                        "正文夹行注释「{}」没有印刷题号对应，未计为第{n}题订正",
                        text(&r["correction"])
                    ));
                    continue;
                }
                got.push(json!({"number":n,"student":"?","mark":if kind=="勾"{"对"}else{"错"},"correction":if kind=="勾"{""}else{text(&r["correction"])},
                    "evidence":"学生答案没读出来，只看到红笔","ids":rows(&r["ids"])}));
            }
        }
        got.sort_by_key(|r| rnum(r).parse::<usize>().unwrap_or(999));
        output.push(json!({"material":title,"type":text(&g["type"]),"items":got}));
    }
    let notes: Vec<_> = [text(&student["note"]), text(&red["note"])]
        .into_iter()
        .filter(|w| !w.is_empty())
        .collect();
    let used: HashSet<_> = output.iter().flat_map(|g| items(g))
        .flat_map(|r| rows(&r["ids"])).map(string).collect();
    for group in reds {
        for row in items(group) {
            let ids = rows(&row["ids"]);
            if row["red"] == "订正" && !rnum(row).is_empty() && !ids.is_empty()
                && ids.iter().all(|id| !used.contains(&string(id)))
            {
                let title = text(&group["material"]);
                let n = rnum(row);
                warnings.push(format!("未归入篇目的批改：《{title}》第{n}题附近有订正，篇目或题号仍需核对。"));
            }
        }
    }
    let mut result = json!({"materials":output,"note":notes.join("；")});
    if !warnings.is_empty() {
        result["mark_warnings"] = warnings.into();
    }
    result
}

fn rank(v: &Value) -> i32 {
    match text(&v["mark"]) {
        "对" | "错" => 2,
        "看不清" => 1,
        _ => 0,
    }
}

fn merge_row(a: &Value, b: &Value, kind: &str) -> Value {
    let (mut best, other) = if rank(b) > rank(a) {
        (b.clone(), a)
    } else {
        (a.clone(), b)
    };
    let objective = objective(kind);
    let choices: HashSet<_> = [a, b]
        .into_iter()
        .map(|r| text(&r["student"]))
        .filter(|s| option(s))
        .collect();
    if truthy(&best["original_uncertain"])
        || truthy(&other["original_uncertain"])
        || objective && choices.len() > 1
    {
        extend(
            &mut best,
            &json!({"student":"?","original_uncertain":true,"paired_mark_verified":false}),
        );
    } else if matches!(text(&best["student"]), "" | "?")
        && !matches!(text(&other["student"]), "" | "?")
    {
        best["student"] = other["student"].clone();
    }
    if objective
        && ((a["mark"] == "对" && b["mark"] == "错") || (a["mark"] == "错" && b["mark"] == "对"))
    {
        extend(
            &mut best,
            &json!({"mark":"看不清","correction":"","ids":[],"paired_mark_verified":false,"evidence":"上下两次读到的批改符号不一致"}),
        );
    } else if objective && a["mark"] == "错" && b["mark"] == "错" {
        let corrections: HashSet<_> = [a, b]
            .into_iter()
            .map(|v| text(&v["correction"]))
            .filter(|s| option(s))
            .collect();
        let eq_ids = truthy(&a["ids"])
            && rows(&a["ids"]).iter().all(|v| rows(&b["ids"]).contains(v))
            && rows(&b["ids"]).iter().all(|v| rows(&a["ids"]).contains(v));
        if corrections.len() == 1
            && eq_ids
            && !truthy(&a["correction_unclear"])
            && !truthy(&b["correction_unclear"])
        {
            best["correction"] = (*corrections.iter().next().unwrap()).into();
        } else if !corrections.is_empty() && a["correction"] != b["correction"] {
            extend(
                &mut best,
                &json!({"correction":"","ids":[],"paired_mark_verified":false,"correction_unclear":true,"evidence":"两次均读为错，订正字母未能辨清"}),
            );
        }
    }
    for field in ["hint", "before", "after"] {
        if !truthy(&best[field]) {
            best[field] = other.get(field).cloned().unwrap_or(Value::from(""));
        }
    }
    best
}

pub fn merge(halves: &[Value]) -> Value {
    let mut materials = Vec::<Value>::new();
    let mut notes = Vec::new();
    let mut warnings = Vec::new();
    for (index, half) in halves.iter().enumerate() {
        if let Some(note) = half["note"].as_str().filter(|v| !v.is_empty()) {
            notes.push(note);
        }
        for w in rows(&half["mark_warnings"]) {
            if !warnings.contains(w) {
                warnings.push(w.clone());
            }
        }
        for (position, m) in rows(&half["materials"]).iter().enumerate() {
            let title = text(&m["material"]);
            let kind = text(&m["type"]);
            let mut same = materials
                .iter()
                .position(|g| g["type"] == m["type"] && key(text(&g["material"])) == key(title));
            if same.is_none()
                && index > 0
                && position == 0
                && !TITLE.is_match(title)
                && let Some(previous) = materials.last()
            {
                let prior = text(&previous["type"]);
                let supported = |s: &str| objective(s) || s == "语法填空";
                if prior == kind || !supported(prior) || !supported(kind) {
                    same = Some(materials.len() - 1);
                }
            }
            let Some(i) = same else {
                materials.push(m.clone());
                continue;
            };
            let Some(existing) = materials[i]["items"].as_array_mut() else {
                continue;
            };
            for item in items(m) {
                if let Some(j) = existing.iter().position(|v| rnum(v) == rnum(item)) {
                    existing[j] = merge_row(&existing[j], item, kind);
                } else {
                    existing.push(item.clone());
                }
            }
        }
    }
    let mut result = json!({"materials":materials,"note":capped(&notes.join("；"),300)});
    if !warnings.is_empty() {
        result["mark_warnings"] = warnings.into();
    }
    result
}

pub fn resolve_mark_numbers(
    reds: &mut [Value],
    students: &[Value],
    reads: &HashMap<usize, (String, String)>,
) {
    let passage = |s: &str| heading(s).map(str::to_owned).unwrap_or_else(|| key(s));
    let mut hints = HashMap::<(String, String), HashSet<String>>::new();
    for half in students {
        for m in rows(&half["materials"]) {
            for item in items(m) {
                let hint = letters(text(&item["hint"]));
                if hint.len() >= 4 {
                    hints
                        .entry((passage(text(&m["material"])), rnum(item).to_owned()))
                        .or_default()
                        .insert(hint);
                }
            }
        }
    }
    let mut grouped = HashMap::<usize, Vec<(usize, usize)>>::new();
    for (i, r) in reds.iter().enumerate() {
        for (j, m) in rows(&r["marks"]).iter().enumerate() {
            if let Some(key) = text(&m["id"])
                .strip_prefix('R')
                .and_then(|s| s.parse::<usize>().ok())
            {
                grouped.entry(key).or_default().push((i, j));
            }
        }
    }
    for (k, spots) in grouped {
        let marks: Vec<_> = spots.iter().map(|&(i, j)| &reds[i]["marks"][j]).collect();
        let ns: HashSet<_> = marks
            .iter()
            .map(|m| rnum(m).trim())
            .filter(|n| !n.is_empty())
            .collect();
        if ns.len() < 2 {
            continue;
        }
        let word = reads
            .get(&k)
            .filter(|(kind, _)| kind == "字")
            .map(|(_, t)| letters(t))
            .unwrap_or_default();
        let matches: HashSet<_> = marks
            .iter()
            .filter(|m| {
                hints
                    .get(&(passage(text(&m["material"])), rnum(m).to_owned()))
                    .is_some_and(|hs| hs.iter().any(|h| word.starts_with(h)))
            })
            .map(|m| rnum(m).to_owned())
            .collect();
        for (i, j) in spots {
            let mark = &mut reds[i]["marks"][j];
            if matches.len() != 1 {
                extend(mark, &json!({"kind":"归属不明","text":""}));
            } else if !matches.contains(rnum(mark)) {
                mark["number"] = "".into();
            }
        }
    }
}

pub fn apply_marks(look: &mut Value, reads: &HashMap<usize, (String, String)>) {
    if let Some(groups) = look["materials"].as_array_mut() {
        for g in groups {
            if let Some(records) = g["items"].as_array_mut() {
                for item in records {
                    let kinds: Vec<_> = rows(&item["ids"])
                        .iter()
                        .filter_map(|id| id.as_u64().and_then(|n| reads.get(&(n as usize))))
                        .collect();
                    if kinds.is_empty() {
                        continue;
                    }
                    let words: Vec<_> = kinds
                        .iter()
                        .filter(|(k, t)| k == "字" && !t.is_empty())
                        .map(|(_, s)| s.as_str())
                        .collect();
                    let any = |s: &str| kinds.iter().any(|(k, _)| k == s);
                    let (red, correction) = if any("勾") && !any("叉") {
                        ("勾", String::new())
                    } else if !words.is_empty() {
                        ("订正", words.join(" "))
                    } else if any("叉") || any("划线") {
                        ("叉", String::new())
                    } else {
                        ("无", String::new())
                    };
                    item["red"] = red.into();
                    item["correction"] = correction.into();
                }
            }
        }
    }
}
