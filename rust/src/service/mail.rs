use super::{Control, log::Log, supervisor::event};
use crate::{
    config::{Settings, truthy},
    cursor::ledger::kv,
    history_api::ApiError,
    store::rows,
};
use chrono::{DateTime, Local, NaiveDateTime, Utc};
use lettre::{
    Message, SmtpTransport, Transport, message::Mailbox,
    transport::smtp::authentication::Credentials,
};
use regex::{Captures, Regex};
use rusqlite::{Connection, params};
mod notice;
pub(crate) use notice::start;
pub use notice::{test, tick};
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    fs,
    io::{Read, Seek, SeekFrom},
    path::Path,
    sync::{Arc, LazyLock},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};
static RULES: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../resources/mail_rules.json")).unwrap()
});
static CATS: LazyLock<Vec<(Regex, Value)>> = LazyLock::new(|| {
    RULES["CATEGORIES"]
        .as_array()
        .unwrap()
        .iter()
        .map(|r| (Regex::new(s(r, "pattern")).unwrap(), r.clone()))
        .collect()
});
static GROUP_HINT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(GROUP_[A-Z_]+):([^，,；;）)\n]+)").unwrap());
static QUOTE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"（[^（）\n]{0,80}…）").unwrap());
static PHONE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\d{7,}").unwrap());
static QID: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"#(\d+)").unwrap());
static LOG_TIME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)").unwrap());
static FRAME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"^\s+File "([^"]+)", line (\d+), in (\S+)"#).unwrap());
fn s<'a>(v: &'a Value, key: &str) -> &'a str {
    v[key].as_str().unwrap_or("")
}
fn setting<'a>(v: &'a Settings, key: &str) -> &'a str {
    v.values[key].as_str().unwrap_or("").trim()
}
fn limit(v: &str, n: usize) -> String {
    v.chars().take(n).collect()
}
fn stamp(st: &str) -> Option<NaiveDateTime> {
    DateTime::parse_from_rfc3339(st)
        .ok()
        .map(|t| t.with_timezone(&Local).naive_local())
        .or_else(|| NaiveDateTime::parse_from_str(st, "%Y-%m-%dT%H:%M:%S%.f").ok())
}
fn classify(level: &str, text: &str) -> &'static Value {
    CATS.iter()
        .find(|(p, _)| p.is_match(text))
        .map(|(_, v)| v)
        .unwrap_or_else(|| &RULES["OTHER"][if level == "ERROR" { "ERROR" } else { "WARN" }])
}
fn number(row: &Value) -> Value {
    row["question_id"]
        .as_i64()
        .or_else(|| {
            QID.captures(s(row, "text"))
                .and_then(|cap| cap[1].parse().ok())
        })
        .map(Value::from)
        .unwrap_or_default()
}
fn level(l: &str) -> &str {
    if l == "INFO" {
        "信息"
    } else {
        RULES["LEVEL_NAMES"][l].as_str().unwrap_or(l)
    }
}
fn item(row: &Value, c: &Value, when: f64) -> Value {
    json!({"event":row["id"],"at":row["at"],"level":c["level"].as_str().unwrap_or_else(||s(row,"level")),"raw_level":row["level"],"label":c["label"],"question":number(row),"queued":when})
}
fn stripped(row: &Value) -> &str {
    let text = s(row, "text");
    let group = s(row, "group_name");
    if group.is_empty() {
        text
    } else {
        text.strip_prefix(group)
            .and_then(|s| s.strip_prefix('：'))
            .unwrap_or(text)
    }
}
struct Privacy {
    names: Vec<String>,
    groups: HashSet<String>,
}
impl Privacy {
    fn new(db: &Connection, cfg: &Settings) -> Result<Self, ApiError> {
        let mut names:Vec<_>=rows(db,"SELECT DISTINCT student AS n FROM questions UNION SELECT DISTINCT sender FROM messages",[])?.into_iter().map(|r|s(&r,"n").trim().to_owned()).filter(|s|s.chars().count()>=2).collect();
        names.sort_by_key(|n| std::cmp::Reverse(n.chars().count()));
        names.dedup();
        let mut groups: HashSet<_> = cfg.values["groups"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .map(str::to_owned)
            .collect();
        groups.insert(setting(cfg, "test_group").into());
        Ok(Self { names, groups })
    }
    fn redact(&self, text: &str) -> String {
        let mut v = text.to_owned();
        for name in &self.names {
            if !self.groups.contains(name) {
                v = v.replace(name, "某学生")
            }
        }
        let v = GROUP_HINT.replace_all(&v, |cap: &Captures| {
            if self.groups.contains(cap[2].trim()) {
                cap[0].to_string()
            } else {
                format!("{}:（别的会话）", &cap[1])
            }
        });
        PHONE
            .replace_all(&QUOTE.replace_all(&v, "（…）"), "…")
            .into_owned()
    }
}
fn code_location(path: &Path, at: &str, p: &Privacy) -> Vec<String> {
    let Some(at) = stamp(at) else { return vec![] };
    let read = || -> std::io::Result<Vec<u8>> {
        let mut f = fs::File::open(path)?;
        let len = f.metadata()?.len();
        f.seek(SeekFrom::Start(len.saturating_sub(2_000_000)))?;
        let mut b = vec![];
        f.read_to_end(&mut b)?;
        Ok(b)
    };
    let bytes = read().unwrap_or_default();
    let txt = String::from_utf8_lossy(&bytes);
    let lines: Vec<_> = txt.lines().collect();
    let index = lines
        .windows(2)
        .enumerate()
        .filter_map(|(i, pair)| {
            let c = LOG_TIME.captures(pair[0])?;
            let moment = NaiveDateTime::parse_from_str(&c[1], "%Y-%m-%d %H:%M:%S").ok()?;
            (pair[1].starts_with("Traceback")
                && (moment - at).num_milliseconds().unsigned_abs() <= 5000)
                .then_some(i + 2)
        })
        .last();
    let Some(index) = index else { return vec![] };
    let mut frames = vec![];
    let mut error = "";
    for ln in &lines[index..] {
        if LOG_TIME.is_match(ln) {
            break;
        }
        if let Some(c) = FRAME.captures(ln) {
            let path = c[1].replace('\\', "/");
            let short = path
                .find("helpdesk/")
                .map(|n| path[n..].to_owned())
                .unwrap_or_else(|| {
                    let parts: Vec<_> = path.split('/').collect();
                    parts[parts.len().saturating_sub(2)..].join("/")
                });
            frames.push(format!("{}:{} in {}", short, &c[2], &c[3]));
        } else if !ln.is_empty() && !ln.starts_with(' ') {
            error = ln
        }
    }
    if frames.len() > 5 {
        frames.drain(..frames.len() - 5);
    }
    if !error.is_empty() {
        frames.push(limit(&p.redact(error), 300))
    }
    frames
}
fn now_question(db: &Connection, num: i64) -> Result<String, ApiError> {
    let Some(r) = rows(
        db,
        "SELECT status,attempts,sent_segments,answer_messages,last_error FROM questions WHERE id=?",
        [num],
    )?
    .pop() else {
        return Ok(String::new());
    };
    let status = s(&r, "status");
    let mut lines = vec![format!(
        "{}（{status}）",
        RULES["STATUS_NAMES"][status].as_str().unwrap_or(status)
    )];
    let count = serde_json::from_str::<Value>(s(&r, "answer_messages"))
        .ok()
        .and_then(|v| v.as_array().map(Vec::len))
        .unwrap_or(0);
    if count > 0 {
        lines.push(format!("已发 {}/{count} 段", r["sent_segments"]))
    }
    lines.push(format!("模型重试 {} 次", r["attempts"]));
    if let Some(err) = r["last_error"].as_str().filter(|e| !e.is_empty()) {
        lines.push(format!("最后错误：{}", limit(err, 160)))
    }
    Ok(lines.join("，"))
}
fn recent(
    db: &Connection,
    r: &Value,
    num: Option<i64>,
    p: &Privacy,
) -> Result<Vec<String>, ApiError> {
    let id = r["id"].as_i64().unwrap_or(0);
    let group = s(r, "group_name");
    let data = if let Some(n) = num {
        rows(
            db,
            "SELECT at, level, text, group_name FROM events WHERE question_id=? AND id<=? ORDER BY id DESC LIMIT 8",
            params![n, id],
        )?
    } else if !group.is_empty() {
        rows(
            db,
            "SELECT at, level, text, group_name FROM events WHERE group_name=? AND id<=? AND level!='INFO' ORDER BY id DESC LIMIT 6",
            params![group, id],
        )?
    } else {
        rows(
            db,
            "SELECT at, level, text, group_name FROM events WHERE id<? AND level!='INFO' ORDER BY id DESC LIMIT 4",
            [id],
        )?
    };
    Ok(data
        .iter()
        .rev()
        .map(|v| {
            format!(
                "{} {} {}",
                stamp(s(v, "at"))
                    .unwrap_or_else(|| Local::now().naive_local())
                    .format("%H:%M:%S"),
                level(s(v, "level")),
                limit(&p.redact(stripped(v)), 140)
            )
        })
        .collect())
}
fn ticket(
    cfg: &Settings,
    db: &Connection,
    i: &Value,
    index: usize,
    p: &Privacy,
) -> Result<String, ApiError> {
    let Some(ev) = rows(
        db,
        "SELECT id,at,level,text,question_id,group_name FROM events WHERE id=?",
        [i["event"].as_i64().unwrap_or_default()],
    )?
    .pop() else {
        return Ok(format!(
            "━━ {index}. [{}] {}\n时间：{}\n（这条记录已从活动记录里清掉）\n",
            level(s(i, "level")),
            s(i, "label"),
            s(i, "at")
        ));
    };
    let c = classify(s(i, "raw_level"), s(&ev, "text"));
    let group = s(&ev, "group_name");
    let num = i["question"].as_i64();
    let when = stamp(s(&ev, "at"))
        .map(|v| v.format("%Y-%m-%d %H:%M:%S").to_string())
        .unwrap_or_else(|| s(&ev, "at").into());
    let mut lines = vec![
        format!(
            "━━ {index}. [{}] {}",
            level(c["level"].as_str().unwrap_or_else(|| s(i, "level"))),
            s(c, "label")
        ),
        format!(
            "时间：{}{}{}",
            when,
            num.map(|n| format!("    题号：#{n}")).unwrap_or_default(),
            if group.is_empty() {
                String::new()
            } else {
                format!("    群：{group}")
            }
        ),
        format!("发生了什么：{}", p.redact(stripped(&ev))),
        format!("在哪一步：{}", s(c, "where")),
        format!("多半是：{}", s(&RULES["SIDES"], s(c, "side"))),
        format!("可能原因：{}", s(c, "causes")),
        format!("怎么查：{}", s(c, "check")),
        format!("怎么修：{}", s(c, "fix")),
    ];
    if let Some(n) = num {
        let state = now_question(db, n)?;
        if !state.is_empty() {
            lines.push(format!("题目现在：{}", p.redact(&state)))
        }
    }
    if ev["level"] == "ERROR" {
        let frames = code_location(&cfg.home.join("autopilot.log"), s(&ev, "at"), p);
        if !frames.is_empty() {
            lines.push("出错位置（autopilot.log 的调用栈）：".into());
            lines.extend(frames.iter().map(|v| format!("  {v}")));
        }
    }
    let prev = recent(db, &ev, num, p)?;
    if !prev.is_empty() {
        lines.push(
            if num.is_some() {
                "这道题最近的记录："
            } else {
                "同一时间附近的警告和报错："
            }
            .into(),
        );
        lines.extend(prev.iter().map(|v| format!("  {v}")));
    }
    let base = format!("http://127.0.0.1:{}/", cfg.values["web_port"]);
    lines.push(if let Some(n) = num {
        format!("打开：工作台 {base}#/questions?open={n} · 运行日志 {base}#/logs?question={n}")
    } else {
        format!("打开：运行日志 {base}#/logs")
    });
    Ok(lines.join("\n") + "\n")
}
pub fn compose(
    cfg: &Settings,
    db: &Connection,
    items: &[Value],
    build: &str,
) -> Result<(String, String), ApiError> {
    let mut items = items.to_vec();
    items.sort_by_key(|i| {
        (
            i["level"] != "ERROR",
            i["event"].as_i64().unwrap_or_default(),
        )
    });
    let Some(head) = items.first() else {
        return Err(ApiError::bad("没有待发送的提醒"));
    };
    let p = Privacy::new(db, cfg)?;
    let mut tickets = Vec::new();
    for (idx, i) in items.iter().enumerate() {
        tickets.push(ticket(cfg, db, i, idx + 1, &p)?)
    }
    let subject = format!(
        "[{}] {}{}{}",
        level(s(head, "level")),
        s(head, "label"),
        head["question"]
            .as_i64()
            .map(|n| format!(" #{n}"))
            .unwrap_or_default(),
        if items.len() > 1 {
            format!(" 等 {} 条", items.len())
        } else {
            String::new()
        }
    );
    let tally = ["ERROR", "WARN"]
        .into_iter()
        .filter_map(|l| {
            let n = items.iter().filter(|i| i["level"] == l).count();
            (n > 0).then(|| format!("{} {n} 条", level(l)))
        })
        .collect::<Vec<_>>()
        .join("，");
    let footer = format!(
        "\n共 {tally}。版本 {build}；日志文件 {}。\n同一类问题、同一道题一小时内只提醒一次。学生名字、学生原话和电话号码已替换成“某学生”“…”。\n链接只能在运行程序的这台电脑上打开。\n",
        cfg.home.join("autopilot.log").display()
    );
    Ok((subject, tickets.join("\n") + &footer))
}
fn build() -> String {
    std::env::current_exe()
        .ok()
        .and_then(|p| fs::read_to_string(p.parent()?.join("BUILD.txt")).ok())
        .map(|s| limit(s.trim(), 80))
        .unwrap_or_else(|| "未知".into())
}
pub fn preview(cfg: &Settings, db: &Connection) -> Result<Value, ApiError> {
    let Some(r)=rows(db,"SELECT id,at,level,text,question_id FROM events WHERE level IN ('WARN','ERROR') AND text NOT LIKE '提醒邮件%' ORDER BY id DESC LIMIT 1",[])?.pop()else{return Ok(json!({"subject":"","body":"还没有警告或报错。"}))};
    let it = item(&r, classify(s(&r, "level"), s(&r, "text")), 0.);
    let (subject, body) = compose(cfg, db, &[it], &build())?;
    Ok(json!({ "subject":subject,"body":body}))
}
