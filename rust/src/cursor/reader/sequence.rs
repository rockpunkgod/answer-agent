use super::*;
use crate::cursor::{
    fingerprint::{norm_name, similar},
    locator::clock_time,
    receipts,
};
use answer_vision::{photo_fragments, photos::same_picture};
use chrono::{Datelike, NaiveDate, TimeDelta};
use regex::Regex;
use std::{
    collections::BTreeSet,
    ops::Deref,
    sync::{Arc, LazyLock},
};
#[derive(Clone)]
pub struct Bubble {
    pub message: Arc<ChatMessage>,
    verified_name: Arc<std::sync::OnceLock<String>>,
    pub page: usize,
    pub slot: usize,
}
impl Deref for Bubble {
    type Target = ChatMessage;
    fn deref(&self) -> &ChatMessage {
        &self.message
    }
}
impl Bubble {
    pub fn name(&self) -> &str {
        self.verified_name
            .get()
            .map_or(self.message.sender.as_str(), String::as_str)
    }
    pub fn name_cut(&self) -> bool {
        self.verified_name.get().is_none() && self.message.sender_cut
    }
    pub fn record(&self) -> Value {
        let mut v = self.message.record();
        if let Some(name) = self.verified_name.get() {
            v["sender"] = json!(name);
            v["sender_cut"] = false.into();
            v["extra"]["sender_verified_overlap"] = true.into()
        }
        v
    }
    pub fn id(&self) -> (usize, usize) {
        (self.page, self.slot)
    }
}
pub fn wrap(messages: Vec<ChatMessage>, page: usize) -> Vec<Bubble> {
    messages
        .into_iter()
        .enumerate()
        .map(|(slot, m)| Bubble {
            page,
            slot,
            message: Arc::new(m),
            verified_name: Arc::default(),
        })
        .collect()
}
pub fn records(view: &[Bubble]) -> Vec<Value> {
    view.iter().map(|m| m.record()).collect()
}
pub(super) fn counted(view: &[Bubble]) -> usize {
    view.iter()
        .filter(|v| {
            v.side == "left"
                || v.side == "center" && read_anchor::recall(&v.text).is_some_and(|(mine, _)| !mine)
        })
        .count()
}
fn translated(a: &Bubble, b: &Bubble, shift: Option<i32>) -> bool {
    shift.is_some_and(|s| {
        s >= 0
            && (a.bounds[1] - b.bounds[1] - s).abs() <= 6
            && (a.bounds[3] - b.bounds[3] - s).abs() <= 6
    })
}
fn match_photo(a: &Bubble, b: &Bubble) -> bool {
    a.thumb
        .as_ref()
        .zip(b.thumb.as_ref())
        .is_some_and(|(x, y)| same_picture(x, y))
}
fn clean(m: &Bubble) -> bool {
    !m.name().is_empty() && !m.name_cut()
}
fn merge(older: &mut [Bubble], newer: &[Bubble], shift: Option<i32>) {
    if older.len() != newer.len() || older.is_empty() {
        return;
    }
    let landmarks = older
        .iter()
        .zip(newer)
        .filter(|(a, b)| !a.fingerprint.is_empty() && a.fingerprint == b.fingerprint)
        .map(|(a, _)| (a.side, a.kind, &a.fingerprint))
        .collect::<BTreeSet<_>>()
        .len();
    let contextual = shift.is_none()
        && landmarks >= 2
        && older.iter().zip(newer).any(|(a, b)| {
            a.side == "left"
                && b.side == "left"
                && clean(a)
                && clean(b)
                && norm_name(a.name()) == norm_name(b.name())
                && a.fingerprint == b.fingerprint
        });
    for (a, b) in older.iter_mut().zip(newer) {
        let moved = translated(a, b, shift);
        if !(moved || contextual)
            || a.side != "left"
            || b.side != "left"
            || a.kind != b.kind
            || clean(a) == clean(b)
        {
            continue;
        }
        if (a.fingerprint.is_empty() || a.fingerprint != b.fingerprint)
            && !(moved && a.kind == "image" && match_photo(a, b))
        {
            continue;
        }
        let (known, unknown) = if clean(a) { (&*a, b) } else { (b, &*a) };
        if !unknown.name().is_empty()
            && !norm_name(known.name()).contains(&norm_name(unknown.name()))
        {
            continue;
        }
        let _ = unknown.verified_name.set(known.name().to_owned());
    }
}
pub fn join(mut older: Vec<Bubble>, newer: &[Bubble], shift: Option<i32>) -> Vec<Bubble> {
    let old = records(&older);
    let new = records(newer);
    let n = (1..=older.len().min(newer.len()))
        .rev()
        .find(|&n| {
            (0..n).all(|j| {
                let i = older.len() - n + j;
                let (a, b) = (&older[i], &newer[j]);
                receipts::same(&old[i], &new[j])
                    || translated(a, b, shift)
                        && a.side == b.side
                        && a.kind == "image"
                        && b.kind == "image"
                        && (!clean(a)
                            || !clean(b)
                            || similar(&norm_name(a.name()), &norm_name(b.name())) >= 0.8)
                        && match_photo(a, b)
            })
        })
        .unwrap_or(0);
    let start = older.len() - n;
    merge(&mut older[start..], &newer[..n], shift);
    older.extend_from_slice(&newer[n..]);
    older
}
pub fn fresh_join(
    mut older: Vec<Bubble>,
    newer: &[Bubble],
    all: &[Bubble],
    shift: Option<i32>,
) -> Option<Vec<Bubble>> {
    let n = match shift {
        Some(v) if v <= 0 => return None,
        None => {
            let n = receipts::overlap(&records(&older), &records(newer), false, false);
            if n == 0 {
                return None;
            }
            let common = &older[older.len() - n..];
            let off = common[0].bounds[1] - newer[0].bounds[1];
            if off <= 4
                || common
                    .iter()
                    .zip(newer)
                    .any(|(a, b)| (a.bounds[1] - b.bounds[1] - off).abs() > 6)
                || common[0].kind == "image"
                    && common
                        .iter()
                        .map(|a| (a.side, &a.fingerprint))
                        .collect::<BTreeSet<_>>()
                        .len()
                        == 1
            {
                return None;
            }
            n
        }
        Some(v) => (1..=older.len().min(newer.len()))
            .rev()
            .find(|&n| {
                older[older.len() - n..].iter().zip(newer).all(|(a, b)| {
                    (a.bounds[1] - b.bounds[1] - v).abs() <= 6
                        && a.side == b.side
                        && a.kind == b.kind
                })
            })
            .unwrap_or(0),
    };
    let k = older.len() - n;
    if n <= all.len() {
        merge(&mut older[k..], &all[..n], shift);
        older.extend_from_slice(&all[n..]);
    }
    Some(older)
}
pub fn impossible(view: &[Bubble], anchor: usize, seen: &str) -> bool {
    static RE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日").unwrap());
    let Some(day) = seen
        .get(..10)
        .and_then(|v| NaiveDate::parse_from_str(v, "%Y-%m-%d").ok())
    else {
        return false;
    };
    view.iter()
        .skip(anchor + 1)
        .filter(|m| m.side == "center")
        .any(|m| {
            RE.captures(&m.text)
                .and_then(|v| {
                    let month = v[2].parse().ok()?;
                    let year = v
                        .get(1)
                        .and_then(|s| s.as_str().parse().ok())
                        .unwrap_or(day.year() - i32::from(month > day.month()));
                    NaiveDate::from_ymd_opt(year, month, v[3].parse().ok()?)
                })
                .is_some_and(|date| date < day - TimeDelta::days(2))
        })
}
pub(super) struct Batch<'a> {
    pub db: &'a Connection,
    pub st: &'a Settings,
    pub group: &'a str,
    pub latest: &'a [Bubble],
    pub at: &'a str,
    pub epoch: f64,
    pub burst: bool,
    pub expected: usize,
    pub last_read: Option<f64>,
}
impl Batch<'_> {
    pub fn student(&self, m: &Bubble) -> bool {
        m.side == "left" && !m.name().is_empty() && !roles::is_staff(self.st, m.name())
    }
    fn replied(&self, a: &[Bubble]) -> bool {
        a.iter()
            .any(|m| m.side == "right" || m.side == "left" && roles::is_staff(self.st, m.name()))
    }
    fn clock(&self, m: &Bubble) -> Option<f64> {
        (m.side == "center")
            .then(|| clock_time(&m.text, self.at))
            .flatten()
            .and_then(|s| ledger::event_timestamp(&s))
    }
    pub fn enough(&self, all: &[Bubble], added: &[Bubble]) -> bool {
        (!self.burst || added.iter().any(|m| self.clock(m).is_some()) || self.replied(added))
            && counted(all) >= self.expected
    }
    fn fresh(&self, rows: &[Bubble]) -> Option<usize> {
        let deadline = self.st.values["answer_deadline_minutes"]
            .as_f64()
            .filter(|&n| n != 0.)
            .unwrap_or(60.)
            * 60.;
        rows.iter().enumerate().find_map(|(i, m)| {
            let t = self.clock(m)?;
            ((-300. ..=deadline).contains(&(self.epoch - t))
                && (self.last_read.is_none_or(|r| t > r)
                    || i >= rows.len().saturating_sub(self.latest.len())))
            .then_some(i)
        })
    }
    pub fn start(&self, rows: &[Bubble]) -> Result<(usize, bool)> {
        let edge = rows.len().saturating_sub(self.latest.len());
        if !self.burst || self.expected > 0 || rows.is_empty() || self.replied(self.latest) {
            return Ok((edge, false));
        }
        let mut i = edge;
        while i < rows.len() && self.clock(&rows[i]).is_some() {
            i += 1
        }
        if i == rows.len() || !self.student(&rows[i]) {
            return Ok((edge, false));
        }
        let sender = rows[i].name();
        let name = roles::canonical(self.db, self.group, sender, true)?;
        let mut top = i;
        while top > 0
            && self.student(&rows[top - 1])
            && roles::canonical(self.db, self.group, rows[top - 1].name(), true)? == name
        {
            top -= 1
        }
        let Some(last) = self.last_read else {
            return Ok((top, top == 0 && self.fresh(self.latest).is_none()));
        };
        let mut proven = top;
        let mut time = self.epoch + 300.;
        for j in (0..top).rev() {
            let m = &rows[j];
            if self.student(m) && m.name() == sender {
                continue;
            }
            let Some(t) = self.clock(m).filter(|t| *t > last && *t <= time) else {
                return Ok((proven, false));
            };
            time = t;
            proven = j
        }
        Ok((proven, true))
    }
    pub fn edge(&self, clip: &image::RgbImage, rows: &[Bubble]) -> Option<usize> {
        let hits = rows
            .iter()
            .enumerate()
            .filter(|(_, m)| {
                m.side == "left"
                    && m.kind == "image"
                    && !m.cut
                    && m.thumb
                        .as_ref()
                        .is_some_and(|v| photo_fragments::score(clip, v).unwrap_or(0.) != 0.)
            })
            .map(|(i, _)| i)
            .collect::<Vec<_>>();
        if hits.len() != 1 {
            return None;
        }
        let i = hits[0];
        let rest = &rows[i + 1..];
        (rest.len() <= self.latest.len()
            && rest
                .iter()
                .zip(self.latest)
                .all(|(a, b)| receipts::same(&a.record(), &b.record())))
        .then_some(i)
    }
    pub fn same_student(&self, m: &Bubble) -> Result<bool> {
        Ok(self.student(m)
            && roles::canonical(self.db, self.group, m.name(), true)?
                == roles::canonical(self.db, self.group, self.latest[0].name(), true)?)
    }
    pub fn finish(&self, rows: Vec<Bubble>, edge: Option<(usize, usize)>) -> Result<Vec<Bubble>> {
        let g = self.group;
        let mut starts = vec![];
        let mut why = vec![];
        if let Some(idx) = edge.and_then(|id| rows.iter().position(|m| m.id() == id)) {
            let m = &rows[idx];
            let name = roles::canonical(self.db, g, m.name(), true)?;
            let exists=self.db.query_row("SELECT EXISTS(SELECT 1 FROM messages WHERE group_name=? AND sender=? AND side='left' AND kind='image' AND fingerprint=?)",params![g,name,m.fingerprint],|r|r.get::<_,bool>(0))?;
            if !exists {
                starts.push(idx);
                why.push("在相邻两屏核实了屏顶露出的同学手稿".to_owned());
            }
        }
        if self.burst
            && let Some(i) = self.fresh(&rows)
        {
            starts.push(i);
            why.push(format!("这一批消息的开头（{}）", rows[i].text))
        }
        if self.expected > 0 {
            let n = counted(&rows);
            let exp = self.expected;
            if n < exp {
                notice(
                    self.db,
                    g,
                    None,
                    self.at,
                    "WARN",
                    &format!(
                        "{g}：企业微信显示 {exp} 条未读，补读范围内只找到 {n} 条，需核对是否漏收"
                    ),
                )?
            }
            let mut total = 0;
            let mut start = 0;
            for (i, r) in rows.iter().enumerate().rev() {
                total += counted(std::slice::from_ref(r));
                if total >= exp {
                    start = i;
                    break;
                }
            }
            starts.push(start);
            why.push(format!("企业微信显示的 {exp} 条未读"))
        }
        if self.burst && self.expected == 0 && !self.replied(self.latest) {
            let (top, _) = self.start(&rows)?;
            if top < rows.len().saturating_sub(self.latest.len()) {
                starts.push(top);
                why.push("同一学生这一串消息的开头".into())
            }
        }
        let Some(&i) = starts.iter().min() else {
            return Ok(self.latest.to_vec());
        };
        let kept = rows[i..].to_vec();
        if kept.len() > self.latest.len() {
            notice(
                self.db,
                g,
                None,
                self.at,
                "INFO",
                &format!(
                    "{g}：往上补读到{}，比当前一屏多收 {} 条",
                    why.join("、"),
                    kept.len() - self.latest.len()
                ),
            )?
        }
        Ok(kept)
    }
}
