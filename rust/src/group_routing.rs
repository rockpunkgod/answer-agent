//! Native backend ownership. Group enablement remains a separate setting.
use crate::config::Settings;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};

pub fn routes(st: &Settings) -> Value {
    let rust: Vec<_> = st.values["groups"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect();
    json!({"rust":rust,"official":[]})
}

pub fn require_group(st: &Settings, group: &str) -> Result<(), String> {
    if st.values["groups"]
            .as_array()
            .is_some_and(|groups| groups.iter().any(|g| g == group))
    {
        Ok(())
    } else {
        Err(format!("群「{group}」未配置"))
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
