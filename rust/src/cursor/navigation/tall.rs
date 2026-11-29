use super::{DesktopWindow, NativeNavigation, Result, Screen, content_shift, err, lock, wait};
use crate::cursor::{
    chat::{ChatMessage, Row},
    fingerprint::{shared_run, text_key},
    ledger,
};
use chrono::Local;
use rusqlite::{Connection, params};
use serde_json::json;
type Line = (i32, usize, i32, String);

fn recovered(
    cut: &ChatMessage,
    sender: &str,
    text: String,
    key: String,
    source: serde_json::Value,
) -> ChatMessage {
    ChatMessage {
        side: cut.side,
        sender: sender.into(),
        kind: "text",
        text,
        fingerprint: key,
        bounds: cut.bounds,
        cut: false,
        sender_cut: false,
        thumb: None,
        extra: json!({"tall":source}),
    }
}
pub fn known_tall(db: &Connection, g: &str, cut: &ChatMessage) -> Result<Option<ChatMessage>> {
    let lines = cut.text.split('\n').collect::<Vec<_>>();
    let s = if lines.len() > 1 {
        lines[1..].join("\n")
    } else {
        cut.text.clone()
    };
    let tail = text_key(&s.chars().skip(2).collect::<String>());
    let n = tail.chars().count();
    if n < 12 {
        return Ok(None);
    }
    let matches = |key: &str| {
        key.chars().count() > n
            && (key.contains(&tail) || shared_run(&tail, key) as f64 >= n as f64 * 0.85)
    };
    let mut stmt=db.prepare("SELECT sender,fingerprint,text FROM messages WHERE group_name=? AND kind='text' AND side=? ORDER BY id DESC LIMIT 300")?;
    let mut rows = stmt.query(params![g, cut.side])?;
    while let Some(row) = rows.next()? {
        let key = row.get::<_, Option<String>>(1)?.unwrap_or_default();
        if matches(&key) {
            let sender = row.get::<_, Option<String>>(0)?.unwrap_or_default();
            let text = row.get::<_, Option<String>>(2)?.unwrap_or_default();
            return Ok(Some(recovered(
                cut,
                if sender.is_empty() {
                    &cut.sender
                } else {
                    &sender
                },
                text,
                key,
                json!("known"),
            )));
        }
    }
    if cut.side == "right" {
        for entry in ledger::recent(db, g, 60)?.into_iter().rev() {
            let text = entry["text"].as_str().unwrap_or_default();
            let key = text_key(text);
            if matches(&key) {
                return Ok(Some(recovered(
                    cut,
                    "",
                    text.to_owned(),
                    key,
                    json!("ledger"),
                )));
            }
        }
    }
    Ok(None)
}
fn collect_line(
    f: &mut Vec<Line>,
    rows: &[Row],
    s: &Screen,
    cut: &ChatMessage,
    offset: i32,
    step: usize,
    top: i32,
) {
    let l = s.layout.chat;
    for (b, text, conf) in rows {
        if *conf < 0.3 || b[1] <= 1 || b[3] >= l.bottom - l.top - 2 {
            continue;
        }
        let y = b[1] + l.top;
        let x = b[0] + b[2] + 2 * l.left;
        if 2 * (cut.bounds[0] - 4) <= x
            && x <= 2 * (cut.bounds[2] + 4)
            && y >= top - 3
            && b[3] + l.top <= cut.bounds[3] + offset + 3
        {
            f.push((y - offset, step, b[0], text.to_owned()));
        }
    }
}
pub fn join_found(mut data: Vec<Line>) -> String {
    data.sort();
    let mut groups: Vec<Vec<Line>> = vec![];
    for row in data {
        if groups.last().is_none_or(|g| row.0 - g[0].0 > 6) {
            groups.push(vec![]);
        }
        groups.last_mut().unwrap().push(row);
    }
    let mut lines = vec![];
    for group in groups {
        let mut by: Vec<(usize, Vec<(i32, String)>)> = vec![];
        for (_, step, x, s) in group {
            if let Some((_, v)) = by.iter_mut().find(|(k, _)| *k == step) {
                v.push((x, s));
            } else {
                by.push((step, vec![(x, s)]));
            }
        }
        let mut best = String::new();
        for (_, mut words) in by {
            words.sort();
            let s = words
                .into_iter()
                .map(|(_, t)| t)
                .collect::<Vec<_>>()
                .join(" ");
            if s.chars().count() > best.chars().count() {
                best = s;
            }
        }
        lines.push(best);
    }
    lines.join("\n").trim().into()
}
impl NativeNavigation {
    fn put_notice(&self, group: &str, level: &str, text: &str) -> Result<()> {
        if let Some(p) = &self.db_path {
            let mut db = Connection::open(p)?;
            let tx = db.transaction()?;
            if level == "activity" {
                let since = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_secs_f64();
                ledger::put(
                    &tx,
                    "activity:window",
                    &json!({"what":text,"group":group,"question_id":null,"since":since}),
                )?;
            } else {
                tx.execute(
                    "INSERT INTO events(at,level,text,question_id,group_name) VALUES(?,?,?,NULL,?)",
                    params![
                        Local::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, false),
                        level,
                        text,
                        group
                    ],
                )?;
                tx.execute(
                    "DELETE FROM events WHERE id < (SELECT MAX(id)-5000 FROM events)",
                    [],
                )?;
            }
            tx.commit()?;
        }
        Ok(())
    }
    fn return_after_tall(
        &mut self,
        d: &mut DesktopWindow,
        g: &str,
        origin: &Screen,
        steps: i32,
    ) -> Result<()> {
        if steps != 0 {
            let current = self.capture(d, g)?;
            self.scroll(d, &current, -steps)?;
            wait(400);
        }
        for _ in 0..4 {
            let s = self.capture(d, g)?;
            if origin.same(&s) {
                return Ok(());
            }
            let below = content_shift(&s.bitmap, s.layout.chat, &origin.bitmap, origin.layout.chat);
            let above = content_shift(&origin.bitmap, origin.layout.chat, &s.bitmap, s.layout.chat);
            if above == Some(0) || below == Some(0) {
                return Ok(());
            }
            let unit = self.per_notch(g, &origin.layout);
            if let Some(p) = above.filter(|&p| p > 0) {
                self.scroll(d, &s, -((p as f64 / unit).round_ties_even() as i32).max(1))?;
            } else if let Some(p) = below.filter(|&p| p > 0) {
                self.scroll(d, &s, ((p as f64 / unit).round_ties_even() as i32).max(1))?;
            } else {
                break;
            }
            wait(400);
        }
        self.record_failure(d, g, "tall_restore", None);
        Err(super::viewport("TALL_BUBBLE_RESTORE"))
    }
    pub fn read_tall(
        &mut self,
        d: &mut DesktopWindow,
        g: &str,
        origin: &Screen,
        cut: &ChatMessage,
    ) -> Result<Option<ChatMessage>> {
        let mut scrolled = 0;
        let result = (|| {
            let mut lines = vec![];
            let first = lock(d)?
                .rows(&origin.bitmap, false, false)
                .map_err(|e| err(&e.to_string()))?;
            collect_line(
                &mut lines,
                &first,
                origin,
                cut,
                0,
                0,
                origin.layout.chat.top,
            );
            let (mut offset, mut seen_top) = (0, false);
            let mut sender = cut.sender.clone();
            let mut current = None;
            for step in 1..=40 {
                self.beat();
                let s = current.as_ref().unwrap_or(origin);
                let b = s.layout.chat;
                let n = (((b.bottom - b.top) as f64 * 0.6 / self.per_notch(g, &s.layout)).floor()
                    as i32)
                    .max(1);
                self.scroll(d, s, n)?;
                scrolled += n;
                wait(400);
                let mut older = None;
                for _ in 0..3 {
                    let next = self.capture(d, g)?;
                    if let Some(px) = content_shift(&s.bitmap, b, &next.bitmap, next.layout.chat)
                        .filter(|&p| p > 0)
                    {
                        older = Some((px, next));
                        break;
                    }
                    wait(600);
                }
                let Some((px, mut next)) = older else {
                    return Ok(None);
                };
                self.observe_shift(g, s, &next, n);
                offset += px;
                let ly = next.layout.chat;
                let target = ly.bottom.min(cut.bounds[3] + offset) - 5;
                let Some(part) = next
                    .parse_plain(d)?
                    .messages
                    .iter()
                    .rev()
                    .find(|m| {
                        m.side == cut.side
                            && m.bounds[0] <= cut.bounds[2] + 4
                            && m.bounds[2] >= cut.bounds[0] - 4
                            && m.bounds[1] <= target
                            && target <= m.bounds[3] + 3
                    })
                    .cloned()
                else {
                    return Ok(None);
                };
                let visible = part.bounds[1] > ly.top + 2;
                let rows = lock(d)?
                    .rows(&next.bitmap, false, false)
                    .map_err(|e| err(&e.to_string()))?;
                collect_line(
                    &mut lines,
                    &rows,
                    &next,
                    cut,
                    offset,
                    step,
                    if visible { part.bounds[1] } else { ly.top },
                );
                if visible {
                    if !part.sender.is_empty() || cut.side != "left" || seen_top {
                        if !part.sender.is_empty() {
                            sender = part.sender;
                        }
                        let text = join_found(lines);
                        if text.is_empty() {
                            return Ok(None);
                        }
                        return Ok(Some(recovered(
                            cut,
                            &sender,
                            text.clone(),
                            text_key(&text),
                            json!(true),
                        )));
                    }
                    seen_top = true;
                }
                current = Some(next);
            }
            Ok(None)
        })();
        self.return_after_tall(d, g, origin, scrolled)?;
        result
    }
    /// The reader's normal entry point, including an over-height text that is cut on every page.
    pub fn page_messages(
        &mut self,
        d: &mut DesktopWindow,
        g: &str,
        s: &Screen,
        previous: u8,
    ) -> Result<Vec<ChatMessage>> {
        let parsed = self.messages(d, s, previous)?;
        self.complete_page_messages(d, g, s, parsed)
    }
    pub(crate) fn complete_page_messages(
        &mut self,
        d: &mut DesktopWindow,
        g: &str,
        s: &Screen,
        parsed: crate::cursor::chat::ParsedChat,
    ) -> Result<Vec<ChatMessage>> {
        let cut = parsed
            .messages
            .first()
            .filter(|m| {
                m.kind == "text"
                    && m.side != "center"
                    && m.bounds[1] <= s.layout.chat.top + 2
                    && m.bounds[3] < s.layout.chat.bottom - 3
            })
            .cloned();
        let mut out = parsed
            .messages
            .into_iter()
            .filter(|m| !m.cut)
            .collect::<Vec<_>>();
        let Some(cut) = cut else { return Ok(out) };
        let b = s.layout.chat;
        let room = b.bottom - 20.max(((b.bottom - b.top) as f64 * 0.06) as i32) - cut.bounds[3];
        if room as f64 >= self.per_notch(g, &s.layout) {
            return Ok(out);
        }
        if let Some(p) = &self.db_path {
            let db = Connection::open_with_flags(p, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)?;
            if let Some(m) = known_tall(&db, g, &cut)? {
                out.insert(0, m);
                return Ok(out);
            }
        }
        let tail = text_key(&cut.text);
        let tail = tail
            .chars()
            .skip(tail.chars().count().saturating_sub(40))
            .collect::<String>();
        let key = (g.to_owned(), tail);
        if self.tall_failures.get(&key).copied().unwrap_or(0) >= 3 {
            return Ok(out);
        }
        self.put_notice(
            g,
            "activity",
            &format!("{g}：一条消息比聊天区还高，往上翻屏把它读全"),
        )?;
        if let Some(m) = self.read_tall(d, g, s, &cut)? {
            self.put_notice(
                g,
                "INFO",
                &format!(
                    "{g}：一条比聊天区还高的消息已翻屏读全（{} 字）",
                    m.text.chars().count()
                ),
            )?;
            out.insert(0, m);
        } else {
            let n = self.tall_failures.entry(key).or_default();
            *n += 1;
            if *n == 3 {
                self.put_notice(g,"WARN",&format!("{g}：有一条比聊天区还高的消息三次都没能读全，先跳过；把企业微信窗口拉高后会重新读"))?;
            }
        }
        Ok(out)
    }
}
