use rusqlite::{Connection, OptionalExtension, Result as SqlResult, params, types::ValueRef};
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::path::Path;
use std::time::Duration;

pub struct Store(Connection);

impl Store {
    pub fn open(path: &Path) -> SqlResult<Self> {
        let mut db = Connection::open(path)?;
        db.busy_timeout(Duration::from_secs(30))?;
        db.execute_batch("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;")?;
        let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        tx.execute_batch(include_str!("schema.sql"))?;
        for (table, additions) in [
            (
                "questions",
                &[
                    ("summary", "TEXT"),
                    ("check_note", "TEXT"),
                    ("sent_segments", "INTEGER NOT NULL DEFAULT 0"),
                    ("ack_at", "REAL"),
                    ("context_searched", "INTEGER NOT NULL DEFAULT 0"),
                    ("plan", "TEXT"),
                    ("search_result", "TEXT"),
                    ("intent_result", "TEXT"),
                    ("context_plan", "TEXT"),
                    ("grading", "TEXT"),
                    ("answer_messages", "TEXT"),
                ][..],
            ),
            ("messages", &[("quote", "TEXT")][..]),
            (
                "events",
                &[("question_id", "INTEGER"), ("group_name", "TEXT")][..],
            ),
        ] {
            let columns: HashSet<String> = tx
                .prepare("SELECT name FROM pragma_table_info(?1)")?
                .query_map([table], |row| row.get(0))?
                .collect::<SqlResult<_>>()?;
            for &(name, ty) in additions {
                if !columns.contains(name) {
                    tx.execute_batch(&format!("ALTER TABLE {table} ADD COLUMN {name} {ty}"))?;
                }
            }
        }
        tx.execute_batch("CREATE INDEX IF NOT EXISTS events_question ON events(question_id)")?;
        tx.commit()?;
        Ok(Self(db))
    }

    pub fn get(&self, key: &str) -> SqlResult<Option<Value>> {
        let raw: Option<String> = self
            .0
            .query_row("SELECT value FROM kv WHERE key=?", [key], |r| r.get(0))
            .optional()?;
        raw.map(|s| {
            serde_json::from_str(&s).map_err(|err| {
                rusqlite::Error::FromSqlConversionFailure(
                    0,
                    rusqlite::types::Type::Text,
                    Box::new(err),
                )
            })
        })
        .transpose()
    }

    pub fn put(&self, key: &str, value: &Value) -> SqlResult<()> {
        self.0.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            params![key, value.to_string()])?;
        Ok(())
    }

    pub fn ensure_group(&self, name: &str, initial: bool) -> SqlResult<()> {
        self.0.execute(
            "INSERT OR IGNORE INTO groups(name,enabled) VALUES(?,?)",
            params![name, initial],
        )?;
        Ok(())
    }

    pub fn set_enabled(&self, name: &str, enabled: bool) -> SqlResult<()> {
        self.0.execute("INSERT INTO groups(name,enabled) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled,error_count=0,retry_at=0", params![name,enabled])?;
        Ok(())
    }

    pub fn groups(&self) -> SqlResult<Vec<Value>> {
        rows(&self.0, "SELECT * FROM groups ORDER BY rowid", [])
    }
    pub fn connection(&self) -> &Connection { &self.0 }
    pub fn connection_mut(&mut self) -> &mut Connection { &mut self.0 }

    pub fn question_counts(&self) -> SqlResult<Map<String, Value>> {
        self.0
            .prepare("SELECT status, COUNT(*) FROM questions GROUP BY status")?
            .query_map([], |row| {
                Ok((row.get(0)?, Value::from(row.get::<_, i64>(1)?)))
            })?
            .collect()
    }
}

pub fn rows(db: &Connection, sql: &str, bindings: impl rusqlite::Params) -> SqlResult<Vec<Value>> {
        let mut stmt = db.prepare(sql)?;
        let columns: Vec<String> = stmt.column_names().into_iter().map(str::to_owned).collect();
        stmt.query_map(bindings, |row| {
            let mut value = Map::new();
            for (index, column) in columns.iter().enumerate() {
                let item = match row.get_ref(index)? {
                    ValueRef::Null => Value::Null,
                    ValueRef::Integer(v) => v.into(),
                    ValueRef::Real(v) => v.into(),
                    ValueRef::Text(_) => Value::String(row.get(index)?),
                    ValueRef::Blob(_) => {
                        return Err(rusqlite::Error::InvalidColumnType(
                            index,
                            column.clone(),
                            rusqlite::types::Type::Blob,
                        ));
                    }
                };
                value.insert(column.clone(), item);
            }
            Ok(Value::Object(value))
        })?
        .collect()
}
