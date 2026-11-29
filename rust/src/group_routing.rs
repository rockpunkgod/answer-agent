//! Backend ownership for the mixed-version deployment. Group enablement is a separate setting.
use crate::config::Settings;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};

const RUST_GROUPS: [&str; 3] = ["测试", "测试1群", "测试2群"];

pub fn routes(st: &Settings) -> Value {
    let mut rust = Vec::new();
    let mut official = Vec::new();
    for name in st.values["groups"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
    {
        if RUST_GROUPS.contains(&name) {
            rust.push(name);
        } else {
            official.push(name);
        }
    }
    json!({"rust":rust,"official":official})
}

pub fn require_group(st: &Settings, group: &str) -> Result<(), String> {
    if RUST_GROUPS.contains(&group)
        && st.values["groups"]
            .as_array()
            .is_some_and(|groups| groups.iter().any(|g| g == group))
    {
        Ok(())
    } else {
        Err(format!("群「{group}」不归 Rust 测试版处理"))
    }
}

pub fn require_ticket(db: &Connection, st: &Settings, group: &str, id: i64) -> Result<(), String> {
    require_group(st, group)?;
    let owner: Option<String> = db
        .query_row("SELECT group_name FROM questions WHERE id=?", [id], |row| {
            row.get(0)
        })
        .optional()
        .map_err(|e| e.to_string())?;
    match owner.as_deref() {
        Some(name) if name == group => Ok(()),
        _ => Err(format!("第 {id} 单不属于「{group}」")),
    }
}
