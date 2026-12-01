use std::collections::HashMap;
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::Duration;

use chrono::{Local, SecondsFormat, TimeDelta, TimeZone};
use rusqlite::{Connection, OpenFlags, OptionalExtension, Params, params, params_from_iter};
use serde_json::{Map, Value, json};

#[derive(Debug)]
pub struct ApiError {
    pub status: u16,
    pub message: String,
}

impl ApiError {
    pub(crate) fn bad(message: impl Into<String>) -> Self {
        Self {
            status: 400,
            message: message.into(),
        }
    }
}

impl From<rusqlite::Error> for ApiError {
    fn from(error: rusqlite::Error) -> Self {
        Self {
            status: 500,
            message: error.to_string(),
        }
    }
}

impl From<serde_json::Error> for ApiError {
    fn from(error: serde_json::Error) -> Self {
        Self::bad(error.to_string())
    }
}

type Result<T> = std::result::Result<T, ApiError>;
type Query = HashMap<String, String>;

pub(crate) fn status_text() -> Value {
    json!({
        "COLLECTING":"收集中","READY":"待分析","CLASSIFYING":"分析中","NEEDS_CONTEXT":"补语境中","CLASSIFIED":"待作答",
        "ANSWERING":"作答中","ANSWERED":"待发送","SENDING":"发送中","SENT":"已发送",
        "IGNORED":"非问题","SKIPPED":"已跳过","HUMAN":"人工已答","FAILED":"失败"
    })
}

pub(crate) const TYPES: &[&str] = &[
    "阅读理解",
    "七选五",
    "完形填空",
    "语法填空",
    "读后续写",
    "应用文",
    "作文其他",
    "客观题方法",
    "听力",
    "其他英语问题",
];

pub(crate) fn rows(db: &Connection, sql: &str, bindings: impl Params) -> Result<Vec<Value>> {
    Ok(crate::store::rows(db, sql, bindings)?)
}

pub(crate) fn sql_int(value: &str) -> Result<i64> {
    let text = value.trim();
    // Python int() accepts underscores between digits.
    let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
    let magnitude = digits
        .split('_')
        .all(|s| !s.is_empty() && s.bytes().all(|c| c.is_ascii_digit()));
    if !magnitude {
        return Err(ApiError::bad(format!(
            "invalid literal for int() with base 10: '{value}'"
        )));
    }
    text.replace('_', "").parse().map_err(|_| ApiError {
        status: 500,
        message: "Python int too large to convert to SQLite INTEGER".into(),
    })
}

fn limit(query: &Query, key: &str, default: i64) -> Result<i64> {
    match query.get(key) {
        Some(value) => sql_int(value),
        None => Ok(default),
    }
}

fn text<'a>(row: &'a Value, key: &str) -> &'a str {
    row[key].as_str().unwrap_or_default()
}

fn excerpt(value: &str, limit: usize) -> String {
    value.chars().take(limit).collect()
}

pub struct HistoryApi {
    db: Connection,
    home: PathBuf,
    message_limit: usize,
    answer_delay_seconds: f64,
}

impl HistoryApi {
    pub fn open(home: &Path, message_limit: usize, answer_delay_seconds: f64) -> Result<Self> {
        let db = Connection::open_with_flags(
            home.join("autopilot.db"),
            OpenFlags::SQLITE_OPEN_READ_ONLY,
        )?;
        db.busy_timeout(Duration::from_secs(30))?;
        Ok(Self {
            db,
            home: home.to_path_buf(),
            message_limit,
            answer_delay_seconds,
        })
    }

    pub fn overview(
        &self,
        settings: &crate::config::Settings,
        runtime: &crate::overview::Runtime,
    ) -> Result<Value> {
        crate::overview::overview(&self.db, settings, runtime)
    }

    pub fn remote_state(&self, device: &str, now: f64) -> Result<Value> {
        crate::overview::remote_state(&self.db, device, now)
    }

    pub fn image(&self, target: &str) -> Result<(&'static str, Vec<u8>)> {
        let args = target.split_once('?').map(|(_, q)| q).unwrap_or("");
        let q: Query = form_urlencoded::parse(args.as_bytes())
            .into_owned()
            .filter(|(_, v)| !v.is_empty())
            .collect();
        let id = sql_int(q.get("id").ok_or_else(|| ApiError::bad("'id'"))?)?;
        let original: Option<Option<String>> = self
            .db
            .query_row("SELECT image_path FROM messages WHERE id=?", [id], |r| {
                r.get(0)
            })
            .optional()?;
        let path = original
            .flatten()
            .map(PathBuf::from)
            .filter(|p| q.get("variant").is_none_or(|v| v != "thumb") && p.is_file())
            .unwrap_or_else(|| self.home.join("thumbs").join(format!("{id}.png")));
        let bytes = std::fs::read(&path).map_err(|err| match err.kind() {
            std::io::ErrorKind::NotFound => ApiError::bad(
                format!(
                    "[Errno 2] No such file or directory: {:?}",
                    path.to_string_lossy()
                )
                .replace("\"", "'"),
            ),
            _ => ApiError::bad(err.to_string()),
        })?;
        let kind = if bytes.starts_with(b"\x89PNG") {
            "image/png"
        } else if bytes.starts_with(b"\xff\xd8") {
            "image/jpeg"
        } else {
            match path
                .extension()
                .and_then(|s| s.to_str())
                .unwrap_or("")
                .to_ascii_lowercase()
                .as_str()
            {
                "png" => "image/png",
                "jpg" | "jpeg" | "jpe" => "image/jpeg",
                "gif" => "image/gif",
                "bmp" => "image/bmp",
                "tif" | "tiff" => "image/tiff",
                "webp" => "image/webp",
                "heic" => "image/heic",
                "pdf" => "application/pdf",
                _ => "application/octet-stream",
            }
        };
        Ok((kind, bytes))
    }

    pub fn settings(
        &self,
        settings: &crate::config::Settings,
        bundle: &Path,
    ) -> std::result::Result<Value, String> {
        crate::settings_view::settings_view(settings, &self.db, bundle)
    }

    /// Returns None for paths owned by another part of the workbench.
    pub fn get(&self, target: &str) -> Option<Result<Value>> {
        let (path, args) = target.split_once('?').unwrap_or((target, ""));
        let query = form_urlencoded::parse(args.as_bytes())
            .into_owned()
            .filter(|(_, v)| !v.is_empty())
            .collect::<Query>();
        match path {
            "/api/question" => Some(self.question(&query)),
            "/api/questions" => Some(self.questions(&query)),
            "/api/events" => Some(self.events(&query)),
            "/api/log" => Some(self.log(&query)),
            _ => None,
        }
    }

    fn questions(&self, query: &Query) -> Result<Value> {
        let fields = if query.get("view").is_some_and(|v| v == "summary") {
            "q.id, q.created_at, q.group_name, q.student, q.kind, q.targets, q.status, q.last_error"
        } else {
            "q.*"
        };
        let mut sql = format!(
            "SELECT {fields},
            COALESCE((SELECT substr(group_concat(excerpt, ' '), 1, 80) FROM
                (SELECT substr(text, 1, 80) AS excerpt FROM messages
                 WHERE question_id=q.id AND kind='text' AND text<>'' ORDER BY id LIMIT 80)),
                (SELECT '[图片] ' || substr(COALESCE(text, ''), 1, 40) FROM messages
                 WHERE question_id=q.id ORDER BY id LIMIT 1), '') AS preview,
            (SELECT COUNT(*) FROM messages WHERE question_id=q.id AND kind='image') AS images
            FROM questions q WHERE 1=1"
        );
        let mut args = Vec::<rusqlite::types::Value>::new();
        if let Some(statuses) = query.get("status") {
            let labels: Vec<_> = statuses.split(',').collect();
            sql.push_str(&format!(
                " AND status IN ({})",
                vec!["?"; labels.len()].join(",")
            ));
            args.extend(labels.into_iter().map(|s| s.to_owned().into()));
        }
        if let Some(group) = query.get("group") {
            sql.push_str(" AND group_name=?");
            args.push(group.to_owned().into());
        }
        if let Some(needle) = query.get("q").map(|v| v.trim()).filter(|v| !v.is_empty()) {
            sql.push_str(
                " AND (instr(q.student, ?) OR instr(q.answer, ?) OR instr(preview, ?) OR EXISTS
                (SELECT 1 FROM messages WHERE question_id=q.id AND instr(text, ?)))",
            );
            args.extend((0..4).map(|_| needle.to_owned().into()));
        }
        sql.push_str(" ORDER BY q.id DESC LIMIT ?");
        args.push(limit(query, "limit", 200)?.into());
        Ok(
            json!({"items":rows(&self.db,&sql,params_from_iter(&args))?,"status_text":status_text()}),
        )
    }

    fn question(&self, query: &Query) -> Result<Value> {
        let qid = sql_int(query.get("id").ok_or_else(|| ApiError::bad("'id'"))?)?;
        let row = rows(&self.db, "SELECT * FROM questions WHERE id=?", [qid])?
            .pop()
            .ok_or_else(|| ApiError::bad("'question not found'"))?;
        let mut parts = rows(
            &self.db,
            "SELECT id, kind, text, image_path, seen_at, quote FROM messages WHERE question_id=? ORDER BY id",
            [qid],
        )?;
        for part in &mut parts {
            let original = Path::new(text(part, "image_path")).is_file();
            let thumb = self
                .home
                .join("thumbs")
                .join(format!("{}.png", part["id"]))
                .is_file();
            if let Some(fields) = part.as_object_mut() {
                fields.shift_remove("image_path");
            }
            part["has_original"] = original.into();
            part["has_thumb"] = thumb.into();
        }
        let group = text(&row, "group_name");
        let student = text(&row, "student");
        let history = rows(
            &self.db,
            "SELECT id, status, created_at, kind FROM questions WHERE group_name=? AND student=?
            AND id<>? ORDER BY id DESC LIMIT 10",
            params![group, student, qid],
        )?;
        let pieces = crate::segments::answer_messages(&row, self.message_limit as i64)?;
        let send_after = match (row["ack_at"].as_f64(), text(&row, "status")) {
            (Some(at), "CLASSIFIED" | "ANSWERING" | "ANSWERED") if at != 0.0 => {
                let seconds = at + self.answer_delay_seconds;
                let micros = (seconds * 1e6).round_ties_even() as i64;
                let dt = Local
                    .timestamp_opt(
                        micros.div_euclid(1_000_000),
                        micros.rem_euclid(1_000_000) as u32 * 1000,
                    )
                    .single()
                    .ok_or_else(|| ApiError::bad("timestamp out of range"))?;
                Some(dt.to_rfc3339_opts(SecondsFormat::Secs, false))
            }
            _ => None,
        };
        let since = (Local::now().fixed_offset() - TimeDelta::hours(24))
            .to_rfc3339_opts(SecondsFormat::Secs, false);
        let recent = rows(&self.db,"SELECT id, status, kind, answer, created_at FROM questions WHERE group_name=? AND student=?
            AND id<? AND created_at>=? ORDER BY id DESC LIMIT 6",params![group,student,qid,since])?;
        let mut thread = Vec::new();
        for item in recent.iter().rev() {
            let msgs = rows(
                &self.db,
                "SELECT kind, text FROM messages WHERE question_id=? ORDER BY id",
                [item["id"].as_i64().expect("SQLite INTEGER PRIMARY KEY")],
            )?;
            let words = msgs
                .iter()
                .filter(|m| m["kind"] == "text")
                .map(|m| text(m, "text"))
                .collect::<Vec<_>>()
                .join(" ");
            let images = msgs.iter().filter(|m| m["kind"] == "image").count();
            let brief = if images == 0 {
                words.trim().to_owned()
            } else {
                format!("[图片×{images}] {}", words.trim())
            };
            thread.push(json!({"id":item["id"],"status":item["status"],"kind":item["kind"],"at":item["created_at"],
                "asked": excerpt(&brief,240),"answer":excerpt(text(item,"answer"),360)}));
        }
        let plan = serde_json::from_str::<Value>(text(&row, "plan")).unwrap_or_else(|_| json!([]));
        let timeline = rows(
            &self.db,
            "SELECT at, level, text FROM events WHERE question_id=? ORDER BY id",
            [qid],
        )?;
        let mut delivery = Map::new();
        for key in ["hold", "retry", "pending"] {
            let encoded = self
                .db
                .query_row(
                    "SELECT value FROM kv WHERE key=?",
                    [format!("delivery_{key}:{qid}")],
                    |r| r.get::<_, String>(0),
                )
                .optional()?;
            let value = encoded
                .map(|s| serde_json::from_str::<Value>(&s))
                .transpose()?
                .unwrap_or(Value::Null);
            delivery.insert(key.into(), value);
        }
        Ok(
            json!({"question":row,"parts":parts,"history":history,"thread":thread,"plan":plan,"segments":pieces,
            "send_after":send_after,"timeline":timeline,"delivery":delivery,"types":TYPES,"status_text":status_text()}),
        )
    }

    fn events(&self, query: &Query) -> Result<Value> {
        let mut sql = "SELECT * FROM events WHERE 1=1".to_owned();
        let mut args = Vec::<rusqlite::types::Value>::new();
        if let Some(level) = query.get("level") {
            sql.push_str(" AND level=?");
            args.push(level.clone().into());
        }
        if let Some(group) = query.get("group") {
            sql.push_str(" AND (group_name=? OR text LIKE ?)");
            args.extend([group.clone().into(), format!("{group}%").into()]);
        }
        if let Some(question) = query.get("question") {
            sql.push_str(" AND question_id=?");
            args.push(sql_int(question)?.into());
        }
        sql.push_str(" ORDER BY id DESC LIMIT ?");
        args.push(limit(query, "limit", 300)?.into());
        Ok(json!({"items":rows(&self.db,&sql,params_from_iter(&args))?}))
    }

    fn log(&self, query: &Query) -> Result<Value> {
        let count = limit(query, "lines", 400)?;
        let read = || -> std::io::Result<Vec<u8>> {
            let mut f = File::open(self.home.join("autopilot.log"))?;
            let size = f.metadata()?.len();
            f.seek(SeekFrom::Start(size.saturating_sub(400_000)))?;
            let mut bytes = Vec::new();
            f.read_to_end(&mut bytes)?;
            Ok(bytes)
        };
        let buffer = read().unwrap_or_default();
        let content = String::from_utf8_lossy(&buffer).replace("\r\n", "\n");
        let lines: Vec<_> = content
            .split_terminator([
                '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}',
                '\u{2029}',
            ])
            .collect();
        let start = if count > 0 {
            lines.len().saturating_sub(count as usize)
        } else {
            lines.len().min(count.unsigned_abs() as usize)
        };
        Ok(json!({"text":lines[start..].join("\n")}))
    }
}
