use super::*;
use anyhow::ensure;
use rusqlite::{Connection, OpenFlags, OptionalExtension, backup::Backup};
use std::fmt::Write as _;
use std::time::{Duration, Instant};

fn open_ro(path: &Path) -> Result<Connection> {
    ensure!(path.is_file(), "数据库不存在: {}", path.display());
    let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI;
    let validate = |db: Connection| -> Result<Connection> {
        db.busy_timeout(Duration::from_secs(5))?;
        db.execute_batch("PRAGMA query_only=ON; BEGIN DEFERRED")?;
        db.query_row("SELECT count(*) FROM sqlite_master", [], |r| {
            r.get::<_, i64>(0)
        })?;
        Ok(db)
    };
    match Connection::open_with_flags(path, flags)
        .map_err(anyhow::Error::from)
        .and_then(validate)
    {
        Ok(db) => Ok(db),
        Err(err) => {
            // Immutable SQLite ignores the WAL. Never omit committed WAL frames from a backup or a safety check.
            if fs::metadata(sidecar(path, "-wal")).is_ok_and(|m| m.len() > 0) {
                return Err(err);
            }
            let mut uri = reqwest::Url::from_file_path(path.canonicalize()?)
                .map_err(|_| anyhow::anyhow!("无效 SQLite 路径"))?;
            uri.set_query(Some("mode=ro&immutable=1"));
            validate(Connection::open_with_flags(uri.as_str(), flags)?)
        }
    }
}
pub(super) fn sidecar(db: &Path, suffix: &str) -> PathBuf {
    let mut path = db.as_os_str().to_owned();
    path.push(suffix);
    path.into()
}
pub(super) fn backup_db(src: &Path, dst: &Path) -> Result<String> {
    if let Some(parent) = dst.parent() {
        fs::create_dir_all(parent)?;
    }
    let source = open_ro(src)?;
    let mut target = Connection::open(dst)?;
    let b = Backup::new(&source, &mut target)?;
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        match b.step(128)? {
            rusqlite::backup::StepResult::Done => break,
            rusqlite::backup::StepResult::Busy | rusqlite::backup::StepResult::Locked => {
                ensure!(Instant::now() < deadline, "SQLite online backup timed out");
                std::thread::sleep(Duration::from_millis(30));
            }
            _ => (),
        }
    }
    drop(b);
    drop(target);
    hash_file(dst)
}
pub(super) fn ro(path: &Path) -> Result<Connection> {
    open_ro(path)
}
// Match the historical JSON byte representation used to compare databases across releases.
pub(super) fn legacy_json(v: &Value) -> String {
    match v {
        Value::String(s) => {
            let quoted = serde_json::to_string(s).expect("string");
            let mut out = String::new();
            for c in quoted.chars() {
                if c < '\u{7f}' {
                    out.push(c);
                } else {
                    let mut buf = [0; 2];
                    for u in c.encode_utf16(&mut buf) {
                        write!(out, "\\u{u:04x}").unwrap();
                    }
                }
            }
            out
        }
        Value::Array(a) => format!(
            "[{}]",
            a.iter().map(legacy_json).collect::<Vec<_>>().join(", ")
        ),
        Value::Object(obj) => {
            let numeric = !obj.is_empty() && obj.keys().all(|k| k.parse::<i64>().is_ok());
            let mut keys: Vec<_> = obj.keys().collect();
            if numeric {
                keys.sort_by_key(|k| k.parse::<i64>().unwrap());
            } else {
                keys.sort();
            }
            format!(
                "{{{}}}",
                keys.into_iter()
                    .map(|k| format!("{}: {}", legacy_json(&json!(k)), legacy_json(&obj[k])))
                    .collect::<Vec<_>>()
                    .join(", ")
            )
        }
        _ => v.to_string(),
    }
}
fn row_pairs(db: &Connection, sql: &str, numeric_first: bool) -> Result<Vec<Value>> {
    let mut st = db.prepare(sql)?;
    Ok(st
        .query_map([], |r| {
            let key = if numeric_first {
                json!(r.get::<_, i64>(0)?)
            } else {
                json!(r.get::<_, String>(0)?)
            };
            Ok(json!([key, r.get::<_, String>(1)?]))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?)
}
pub(crate) fn inspect_database(path: &Path) -> Result<Value> {
    let db = open_ro(path)?;
    let integrity: String = db.query_row("PRAGMA integrity_check", [], |r| r.get(0))?;
    let active = row_pairs(
        &db,
        "SELECT id,status FROM questions WHERE status IN ('COLLECTING','READY','CLASSIFYING','NEEDS_CONTEXT','CLASSIFIED','ANSWERING','ANSWERED','SENDING')",
        true,
    )?;
    let pending = row_pairs(
        &db,
        "SELECT kv.key,coalesce(q.status,'') FROM kv LEFT JOIN questions q ON q.id=cast(substr(kv.key,instr(kv.key,':')+1) AS INTEGER) WHERE (kv.key LIKE 'delivery_pending:%' OR kv.key LIKE 'review:%') AND coalesce(q.status,'') NOT IN ('SENT','SKIPPED','IGNORED','HUMAN')",
        false,
    )?;
    let takeover: Option<String> = db
        .query_row(
            "SELECT value FROM kv WHERE key='remote:takeover'",
            [],
            |r| r.get(0),
        )
        .optional()?
        .flatten();
    let seen = takeover
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| {
            v["seen"]
                .as_f64()
                .or_else(|| v["seen"].as_str()?.parse().ok())
        });
    let recent = seen.is_some_and(|s| Utc::now().timestamp_millis() as f64 / 1000.0 - s <= 45.0);
    let mut errors = vec![];
    let mut count = 0;
    let mut high = 0;
    let mut receipt_hash = Sha256::new();
    let mut st = db.prepare("SELECT key,value FROM kv WHERE key GLOB 'send_ledger:*' OR key GLOB 'sent_answer_receipts:*' OR key GLOB 'delivery_confirmed:*' OR key GLOB 'delivered_before:*' ORDER BY key")?;
    let mut ledgers = st.query([])?;
    while let Some(r) = ledgers.next()? {
        let k: String = r.get(0)?;
        let t: Option<String> = r.get(1)?;
        match serde_json::from_str::<Value>(t.as_deref().unwrap_or_default()) {
            Ok(v) => {
                let serialized = legacy_json(&v);
                for field in [k.as_bytes(), serialized.as_bytes()] {
                    receipt_hash.update((field.len() as u64).to_be_bytes());
                    receipt_hash.update(field);
                }
                if !k.starts_with("send_ledger:") && !k.starts_with("sent_answer_receipts:") {
                    continue;
                }
                let Some(items) = v.as_array() else {
                    errors.push(format!("{k}: not a list"));
                    continue;
                };
                if !k.starts_with("send_ledger:") {
                    continue;
                }
                count += items.len();
                high = high.max(
                    items
                        .iter()
                        .filter_map(|v| v["id"].as_i64())
                        .max()
                        .unwrap_or(0),
                );
            }
            Err(e) => errors.push(format!("{k}: invalid JSON ({e})")),
        }
    }
    let mut groups = serde_json::Map::new();
    let mut st = db.prepare("SELECT name,enabled FROM groups")?;
    for pair in st.query_map([], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, Option<i64>>(1)?))
    })? {
        let (k, v) = pair?;
        groups.insert(k, json!(v));
    }
    let count_groups = groups.len();
    let scalar = |sql| db.query_row(sql, [], |r| r.get::<_, i64>(0));
    Ok(
        json!({"integrity":integrity,"active_tickets":active,"pending_locks":pending,"remote_takeover_active":recent,"ledger_entries":count,"ledger_max_id":high,"ledger_errors":errors,"delivery_receipts_sha256":format!("{:x}",receipt_hash.finalize()),"groups_count":count_groups,"groups_hash":&digest(legacy_json(&Value::Object(groups)).as_bytes())[..16],"max_question_id":scalar("SELECT coalesce(max(id),0) FROM questions")?,"max_message_id":scalar("SELECT coalesce(max(id),0) FROM messages")?,"sent_questions_count":scalar("SELECT count(*) FROM questions WHERE status='SENT'")?}),
    )
}
pub(super) fn preflight(home: &Path, install: Option<&Path>, allow: bool) -> Result<Value> {
    let db = inspect_database(&home.join("autopilot.db"))?;
    let in_duty = crate::metrics::in_duty_now(home)?;
    let mut blockers = Vec::new();
    if db["integrity"] != "ok" {
        blockers.push(format!("数据库完整性检查失败: {}", db["integrity"]));
    }
    if !array(&db["active_tickets"]).is_empty() {
        blockers.push(format!("存在在途工单: {}", db["active_tickets"]));
    }
    if !array(&db["pending_locks"]).is_empty() {
        blockers.push(format!("存在未结算发送/复核锁: {}", db["pending_locks"]));
    }
    if db["remote_takeover_active"] == true {
        blockers.push("当前存在活跃手机远程接管".into());
    }
    if !array(&db["ledger_errors"]).is_empty() {
        blockers.push(format!("发送账本校验异常: {}", db["ledger_errors"]));
    }
    let warning = if in_duty && !allow {
        vec!["当前处于值守时段，建议在非值守窗口或确认空闲后执行更新（或传 --allow-during-duty）"]
    } else {
        vec![]
    };
    let find = |name| install.map(|i| i.join(name)).filter(|p| p.is_file());
    let build = find("BUILD.txt")
        .map(fs::read)
        .transpose()?
        .map(|b| String::from_utf8_lossy(&b).trim().to_owned());
    let m = find("release-manifest.json")
        .map(|p| read_json(&p))
        .transpose()?;
    Ok(
        json!({"ready":blockers.is_empty(),"blockers":blockers,"warnings":warning,"in_duty_now":in_duty,"installed_build_txt":build,"installed_version":m.as_ref().map(|v|&v["version"]),"installed_schema_version":m.as_ref().and_then(|v|v.get("schema_version")).cloned().unwrap_or(json!(1)), "database":db,"config_sha256":config_hash(home)?}),
    )
}
