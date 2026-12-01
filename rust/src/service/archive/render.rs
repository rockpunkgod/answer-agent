use super::*;
use std::collections::BTreeMap;

fn block(lines: &mut Vec<String>, body: &str) {
    lines.extend(body.split('\n').map(str::to_owned))
}
fn quotes(asked: &[Value]) -> Vec<String> {
    if asked.is_empty() {
        return vec!["未记录文字提问。".into()];
    }
    asked
        .iter()
        .filter_map(Value::as_str)
        .map(|a| {
            a.lines()
                .map(|l| format!("> {l}"))
                .collect::<Vec<_>>()
                .join("\n")
                + "\n"
        })
        .collect()
}
fn tally(vals: &[Value], k: &str) -> Vec<(String, usize)> {
    let mut counts: Vec<(String, usize)> = vec![];
    for val in vals {
        for name in strings(&val["pain"], k) {
            if let Some((_, n)) = counts.iter_mut().find(|(k, _)| k == &name) {
                *n += 1
            } else {
                counts.push((name.into(), 1))
            }
        }
    }
    counts.sort_by_key(|(_, n)| std::cmp::Reverse(*n));
    counts
}
fn quote_json(v: &Value) -> String {
    crate::completion::wire_json(v)
}
fn common_end(e: &Value, images: &[String], repeated: bool, lines: &mut Vec<String>) {
    if !images.is_empty() {
        block(lines, "## 原图\n");
        for (n, file) in images.iter().enumerate() {
            lines.push(format!("![图片{}]({file})", n + 1))
        }
        lines.push(String::new());
    }
    let h = match (repeated, e["status"] == "HUMAN") {
        (false, false) => "## 讲解",
        (false, true) => "## 讲解（老师人工回复）",
        (true, false) => "## 讲解（第一次的讲解）",
        (true, true) => "## 讲解（第一次的讲解，老师人工回复）",
    };
    lines.extend([
        format!("## 原题（{}）", s(e, "original_source")),
        "".into(),
        "```text".into(),
        or(s(e, "original").trim(), "（没有识别出题面）").into(),
        "```".into(),
        "".into(),
        "## 答案".into(),
        "".into(),
        or(s(e, "summary"), "（无题号答案）").into(),
        "".into(),
        h.into(),
        "".into(),
        or(s(e, "answer").trim(), "未记录讲解正文。").into(),
        "".into(),
    ])
}
fn repeated(e: &Value, sidecar: &Value, images: &[String]) -> String {
    let occ = list(sidecar, "occurrences");
    let count = occ.len();
    let kind = s(e, "kind");
    let know = tally(occ, "knowledge_points");
    let errors = tally(occ, "error_types");
    let ids: Vec<_> = occ.iter().map(id).collect();
    let labels = know.iter().map(|(l, _)| l).collect::<Vec<_>>();
    let mut out = vec![];
    block(
        &mut out,
        &format!(
            "---\nid: {}\nasked_ids: {}\nrepeat_count: {count}\ntype: {}\nknowledge_points: {}\n---\n\n# #{} {kind}（重复 {count} 次）\n\n[返回当日索引](../README.md)\n\n这道题一共被问了 **{count} 次**：\n",
            id(e),
            quote_json(&json!(ids)),
            quote_json(&e["kind"]),
            quote_json(&json!(labels)),
            id(e)
        ),
    );
    for o in occ {
        let target = s(o, "targets");
        out.push(format!(
            "- #{}　{}　{}　{}{}",
            id(o),
            s(o, "date"),
            s(o, "group"),
            s(o, "who"),
            if target.is_empty() {
                String::new()
            } else {
                format!("　第 {target} 题")
            }
        ))
    }
    block(
        &mut out,
        &format!("\n## 学生卡在哪里（{count} 次合并，相同的痛点已合并计数）\n"),
    );
    for group in list(sidecar, "merged") {
        let ids = list(group, "ids")
            .iter()
            .map(|n| format!("#{n}"))
            .collect::<Vec<_>>()
            .join("、");
        out.push(format!(
            "- **{} 次**　{}（{ids}）",
            group["count"],
            s(group, "pain")
        ))
    }
    out.push(String::new());
    let excerpts = occ
        .iter()
        .filter_map(|o| {
            o["pain"]["evidence_quote"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(|q| format!("> #{}：{q}", id(o)))
        })
        .collect::<Vec<_>>();
    if !excerpts.is_empty() {
        block(&mut out, "学生原话摘录\n");
        out.extend(excerpts);
        out.push(String::new());
    }
    let ranked = |v: &[(String, usize)]| {
        v.iter()
            .map(|(k, n)| format!("{k}（{n} 次）"))
            .collect::<Vec<_>>()
            .join("、")
    };
    if !know.is_empty() {
        out.push(format!("- **相关知识点**　{}", ranked(&know)))
    }
    out.push(format!(
        "- **错因类型**　{}",
        or(&ranked(&errors), "现有记录不足以判断")
    ));
    if let Some(advice) = occ
        .iter()
        .rev()
        .map(|o| s(&o["pain"], "advice"))
        .find(|s| !s.is_empty())
    {
        out.push(format!("- **下次可以这样检查**　{advice}"))
    }
    block(&mut out, "\n## 每次的提问\n");
    for o in occ {
        block(
            &mut out,
            &format!("### #{}（{}，{}）\n", id(o), s(o, "date"), s(o, "who")),
        );
        out.extend(quotes(list(o, "asked")));
        out.push(String::new())
    }
    common_end(e, images, true, &mut out);
    out.join("\n")
}
fn cell(v: &Value) -> String {
    let s = if v.is_null() {
        String::new()
    } else {
        display(v)
    };
    s.replace('|', "\\|").replace('\n', "<br>")
}
pub fn question(e: &Value, p: &Value, who: &str, imgs: &[String], sidecar: &Value) -> String {
    if list(sidecar, "occurrences").len() > 1 {
        return repeated(e, sidecar, imgs);
    }
    let target = s(e, "targets").trim();
    let kind = s(e, "kind");
    let suffix = if target.is_empty() {
        String::new()
    } else {
        format!(" · {target}")
    };
    let mut out = vec![];
    block(
        &mut out,
        &format!(
            "---\nid: {}\ngroup: {}\nstudent: {}\ntype: {}\ntargets: {}\nasked_at: \"{}\"\nknowledge_points: {}\nerror_types: {}\n---\n\n# #{} {kind}{suffix}\n\n[返回当日索引](../README.md)\n\n## 学生卡在哪里\n\n{}\n",
            id(e),
            quote_json(&e["group"]),
            quote_json(&json!(who)),
            quote_json(&e["kind"]),
            quote_json(&json!(target)),
            s(e, "created_at"),
            quote_json(&p["knowledge_points"]),
            quote_json(&p["error_types"]),
            id(e),
            or(s(p, "pain_point"), "现有记录不足以定位具体卡点。")
        ),
    );
    if !s(p, "evidence_quote").is_empty() {
        block(&mut out, "学生原话摘录\n");
        out.extend(s(p, "evidence_quote").lines().map(|l| format!("> {l}")));
        out.push(String::new());
    }
    let know = strings(p, "knowledge_points");
    if !know.is_empty() {
        out.push(format!("- **相关知识点**　{}", know.join("、")))
    }
    out.push(format!(
        "- **错因类型**　{}",
        or(&strings(p, "error_types").join("、"), "现有记录不足以判断")
    ));
    if !s(p, "advice").is_empty() {
        out.push(format!("- **下次可以这样检查**　{}", s(p, "advice")))
    }
    block(&mut out, "\n## 学生的提问\n");
    out.extend(quotes(list(e, "asked")));
    out.push(String::new());
    if !list(e, "wrong").is_empty() {
        block(
            &mut out,
            "## 学生做错的空\n\n学生答案和订正是看照片读出来的，可能有误。\n\n| 图 | 篇 | 题号 | 学生答案 | 订正 |\n|---|---|---|---|---|",
        );
        out.extend(list(e, "wrong").iter().map(|w| {
            format!(
                "| {} |",
                ["image", "material", "number", "student", "correction"]
                    .iter()
                    .map(|k| cell(&w[k]))
                    .collect::<Vec<_>>()
                    .join(" | ")
            )
        }));
        out.push(String::new());
    }
    common_end(e, imgs, false, &mut out);
    out.join("\n")
}
pub fn day(date: &str, records: &[Vec<String>]) -> String {
    let mut group_rows: BTreeMap<&str, Vec<&Vec<String>>> = BTreeMap::new();
    for r in records
        .iter()
        .filter(|r| r.first().is_some_and(|d| d == date) && r.len() >= 11)
    {
        group_rows.entry(&r[2]).or_default().push(r)
    }
    let mut out = vec![format!("# {date}"), String::new()];
    for (g, rows) in group_rows {
        block(
            &mut out,
            &format!("## {g}\n\n| 题目 | 学生 | 题型 | 痛点 | 知识点 |\n|---|---|---|---|---|"),
        );
        for r in rows {
            let link = r[10]
                .strip_prefix(&format!("{date}/"))
                .map(str::to_owned)
                .unwrap_or_else(|| format!("../{}", &r[10]));
            let n = r.get(11).and_then(|v| v.parse::<i64>().ok()).unwrap_or(1);
            let rep = if n > 1 {
                format!("（重复第 {n} 次）")
            } else {
                String::new()
            };
            out.push(format!(
                "| {} |",
                [
                    format!("[#{}]({link}){rep}", &r[1]),
                    r[3].clone(),
                    r[4].clone(),
                    r[6].clone(),
                    r[7].clone()
                ]
                .map(|s| s.replace('|', "/").replace('\n', " "))
                .join(" | ")
            ));
        }
        out.push(String::new())
    }
    out.join("\n")
}
pub fn summary(groups: &[Value], links: &BTreeMap<i64, String>, total: usize) -> String {
    let mut lines = vec![];
    block(
        &mut lines,
        &format!("# 痛点汇总\n\n共 {total} 次提问，按相同的卡点归类，次数从多到少。\n"),
    );
    for (n, g) in groups.iter().enumerate() {
        let refs = list(g, "ids")
            .iter()
            .filter_map(Value::as_i64)
            .map(|i| {
                links
                    .get(&i)
                    .map(|f| format!("[#{i}]({f})"))
                    .unwrap_or_else(|| format!("#{i}"))
            })
            .collect::<Vec<_>>()
            .join("、");
        block(
            &mut lines,
            &format!(
                "## {}. {}（{} 次）\n\n涉及：{refs}\n",
                n + 1,
                s(g, "pain"),
                g["count"]
            ),
        );
    }
    lines.join("\n")
}
