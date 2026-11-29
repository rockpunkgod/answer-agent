//! Read-only replay of pre-click boundary capture and chronological receipt search.
use answer_autopilot::cursor::{
    controls::Rect,
    delivery::Result,
    receipts::{self, ChatPage, Pages},
};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value, json};
use std::io::{self, BufRead, Write};

struct ReplayPages<'a>(&'a [Value]);
impl Pages for ReplayPages<'_> {
    fn page(&mut self, i: usize) -> Result<Option<ChatPage>> {
        Ok(self.0.get(i).map(|p| {
            let v = |n: usize| p["chat"][n].as_i64().unwrap_or_default() as i32;
            ChatPage {
                rows: p["rows"].as_array().cloned().unwrap_or_default(),
                chat: Rect {
                    left: v(0),
                    top: v(1),
                    right: v(2),
                    bottom: v(3),
                },
            }
        }))
    }
    fn content_shift(&mut self, _: usize, i: usize) -> Result<Option<i32>> {
        Ok(self.0[i]["shift"].as_i64().map(|n| n as i32))
    }
}
fn main() -> std::result::Result<(), Box<dyn std::error::Error>> {
    let db = Connection::open_with_flags(
        std::env::args().nth(1).ok_or("snapshot path")?,
        OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?;
    let mut out = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let mut source = ReplayPages(v["pages"].as_array().ok_or("pages")?);
        let group = v["group"].as_str().ok_or("group")?;
        let body = v["body"].as_str().ok_or("body")?;
        let first = source.page(0)?.ok_or("latest page")?;
        let before = receipts::capture_boundary(&db, group, &first)
            .map_or_else(|e| json!({"error":e.to_string()}), |v| v);
        let recovered = receipts::recover(&mut source, body, &v["before"])?;
        let found = receipts::find_sent(&db, group, &mut source, body, 12)?;
        serde_json::to_writer(
            &mut out,
            &json!({"boundary":before,"recovered":recovered,"found":found.receipt,"after_anchor":found.after_anchor}),
        )?;
        out.write_all(b"\n")?;
        out.flush()?;
    }
    Ok(())
}
