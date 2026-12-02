//! Legacy sequence-boundary evidence including exact-minute anchors, recalled posts and reloaded photos.
use super::{
    fingerprint::{ack_name_variant, name_similarity, norm_name, plain},
    receipts::same,
};
use chrono::{Datelike, NaiveDate, TimeDelta};
use regex::Regex;
use serde_json::Value;
use std::{collections::BTreeSet, sync::LazyLock};
fn s<'a>(v: &'a Value, k: &str) -> &'a str {
    v[k].as_str().unwrap_or_default()
}
fn clean(v: &Value) -> bool {
    v["sender_cut"] != true && !s(v, "sender").is_empty()
}
fn old(m: &Value) -> Vec<&Value> {
    m["extra"]["previous_observations"]
        .as_array()
        .map(|a| a.iter().collect())
        .unwrap_or_else(|| vec![m])
}
type Clock = (NaiveDate, u32, u32);
pub fn minute(label: &str, observed: &str) -> Option<(NaiveDate, u32, u32)> {
    static RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^(今天|昨天|前天|星期[一二三四五六日天])?(\d{1,2}):(\d{2})$").unwrap()
    });
    let t = label
        .split_whitespace()
        .collect::<String>()
        .replace('：', ":");
    let m = RE.captures(&t)?;
    let hour = m[2].parse().ok()?;
    let min = m[3].parse().ok()?;
    if hour >= 24 || min >= 60 {
        return None;
    }
    let mut date = NaiveDate::parse_from_str(observed.get(..10)?, "%Y-%m-%d").ok()?;
    let weekday = date.weekday().num_days_from_monday() as i64;
    let day = m.get(1).map(|m| m.as_str()).unwrap_or_default();
    let back = match day {
        "昨天" => 1,
        "前天" => 2,
        s if s.starts_with("星期") => {
            let index = "一二三四五六日"
                .chars()
                .position(|ch| Some(ch) == s.replace('天', "日").chars().last())?
                as i64;
            (weekday - index).rem_euclid(7)
        }
        _ => 0,
    };
    date -= TimeDelta::days(back);
    Some((date, hour, min))
}
fn clocks(rows: &[&Value], at: Option<&str>) -> Vec<Option<Clock>> {
    let mut stamp = None;
    rows.iter()
        .map(|v| {
            if v["side"] == "center" {
                stamp = minute(s(v, "text"), at.unwrap_or_else(|| s(v, "seen_at")));
                None
            } else {
                stamp.take()
            }
        })
        .collect()
}
pub fn recall(text: &str) -> Option<(bool, String)> {
    static RE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^(?:来自微信的)?(.+?)撤回了一条消息").unwrap());
    if text.contains("无法撤回") {
        return None;
    }
    let m = RE.captures(text.trim())?;
    let name = m[1].trim();
    Some((
        name == "你",
        if name == "你" {
            String::new()
        } else {
            norm_name(name)
        },
    ))
}
type Score = (bool, usize, bool);
type Candidate = (Score, std::cmp::Reverse<usize>, usize);
struct Search<'a> {
    current: Vec<(usize, &'a Value)>,
    stamps: Vec<Option<Clock>>,
    stored_clocks: Vec<Option<Clock>>,
    ack: &'a str,
    allow_single: bool,
    contextual_only: bool,
}
impl Search<'_> {
    fn find(&self, stored: &[(usize, &Value)]) -> Option<Candidate> {
        let &(j, last) = stored.last()?;
        let last_clock = self.stored_clocks[j];
        let mut best = None;
        for (end, &(index, m)) in self.current.iter().enumerate() {
            let clock = self.stamps[index];
            if last_clock.is_some() && clock.is_some() && clock != last_clock {
                continue;
            }
            if !same(m, last) {
                let preceding = stored.len().checked_sub(2).map(|k| stored[k].1);
                if !(m["side"] == "right"
                    && last["side"] == "right"
                    && m["kind"] == "text"
                    && last["kind"] == "text"
                    && clock.is_some()
                    && clock == last_clock
                    && end > 0
                    && preceding.is_some_and(|p| {
                        p["side"] == "left"
                            && p["kind"] == "text"
                            && s(p, "fingerprint").chars().count() >= 15
                            && same(self.current[end - 1].1, p)
                            && ack_name_variant(
                                s(m, "fingerprint"),
                                s(last, "fingerprint"),
                                s(p, "sender"),
                                self.ack,
                            )
                    }))
                {
                    continue;
                }
            }
            let timed = last_clock.is_some()
                && clock == last_clock
                && plain(s(m, "fingerprint")) == plain(s(last, "fingerprint"))
                && (m["side"] == "right"
                    || clean(m) && norm_name(s(m, "sender")) == norm_name(s(last, "sender")));
            let mut run = 1;
            while run <= end
                && run < stored.len()
                && same(self.current[end - run].1, stored[stored.len() - run - 1].1)
            {
                run += 1
            }
            if run <= end
                && run < stored.len()
                && self.current[end - run].1["extra"]
                    .get("previous_observations")
                    .is_some()
            {
                for before in self.current[..=end - run]
                    .iter()
                    .rev()
                    .flat_map(|(_, m)| old(m).into_iter().rev())
                {
                    if run == stored.len() || !same(before, stored[stored.len() - run - 1].1) {
                        break;
                    }
                    run += 1;
                }
            }
            let streak = &stored[stored.len() - run..];
            let text = streak.iter().any(|(_, r)| r["kind"] == "text");
            let long = m["kind"] == "text"
                && s(m, "fingerprint").chars().count() >= 15
                && stored.iter().filter(|(_, r)| same(m, r)).take(2).count() == 1;
            let first = self.allow_single
                && stored.len() == 1
                && end == 0
                && m["fingerprint"] == last["fingerprint"];
            let sequence = run >= 2
                && (!self.contextual_only
                    || streak
                        .iter()
                        .map(|(_, v)| (s(v, "side"), s(v, "fingerprint")))
                        .collect::<BTreeSet<_>>()
                        .len()
                        >= 2);
            if timed || sequence || !self.contextual_only && (long || first) {
                best = best.max(Some(((timed, run, text), std::cmp::Reverse(end), index)));
            }
        }
        best
    }
}
#[derive(Default)]
pub struct Changes {
    pub recalled: Vec<i64>,
    pub reloaded: Vec<(i64, String)>,
}
fn sequence(
    view: &[&Value],
    tail: &[Value],
    at: &str,
    ack: &str,
    single: bool,
    context: bool,
    changes: &mut Changes,
) -> Option<(Score, usize)> {
    let history = tail.iter().rev().collect::<Vec<_>>();
    let stored = history
        .iter()
        .copied()
        .enumerate()
        .filter(|(_, v)| v["side"] != "center")
        .collect::<Vec<_>>();
    if stored.is_empty() {
        return None;
    }
    let q = Search {
        current: view
            .iter()
            .copied()
            .enumerate()
            .filter(|(_, v)| v["side"] != "center")
            .collect(),
        stamps: clocks(view, Some(at)),
        stored_clocks: clocks(&history, None),
        ack,
        allow_single: single,
        contextual_only: context,
    };
    let mut hit = q.find(&stored);
    if hit.is_none() {
        let mut collapsed = vec![];
        for &(i, v) in &stored {
            if collapsed.last().is_some_and(|(_, last): &(usize, &Value)| {
                ["kind", "side", "sender", "fingerprint"]
                    .iter()
                    .all(|&k| last.get(k) == v.get(k))
            }) {
                continue;
            }
            collapsed.push((i, v));
        }
        if collapsed.len() != stored.len() {
            hit = q.find(&collapsed);
        }
    }
    if hit.is_none() {
        let notices = view
            .iter()
            .filter(|m| m["side"] == "center")
            .filter_map(|m| recall(s(m, "text")))
            .collect::<Vec<_>>();
        let opts = stored
            .iter()
            .enumerate()
            .skip(stored.len().saturating_sub(12))
            .filter(|(_, (_, r))| {
                notices.iter().any(|(right, name)| {
                    if *right {
                        r["side"] == "right"
                    } else {
                        r["side"] == "left"
                            && name_similarity(&norm_name(s(r, "sender")), name) >= 0.8
                    }
                })
            })
            .map(|(i, _)| i)
            .collect::<Vec<_>>();
        'drop: for count in 1..=notices.len().min(3) {
            for mask in (1usize..1usize << opts.len())
                .rev()
                .filter(|m| m.count_ones() == count as u32)
            {
                let dropped = opts
                    .iter()
                    .enumerate()
                    .filter(|(b, _)| mask & (1 << b) != 0)
                    .map(|(_, i)| *i)
                    .collect::<Vec<_>>();
                let rest = stored
                    .iter()
                    .enumerate()
                    .filter_map(|(i, v)| (!dropped.contains(&i)).then_some(*v))
                    .collect::<Vec<_>>();
                if let Some(found) = q.find(&rest) {
                    changes
                        .recalled
                        .extend(dropped.iter().filter_map(|&i| stored[i].1["id"].as_i64()));
                    hit = Some(found);
                    break 'drop;
                }
            }
        }
    }
    let mut reload = &stored[..0];
    if hit.is_none() {
        for n in 1..=3 {
            if stored.len() <= n
                || stored[stored.len() - n..]
                    .iter()
                    .any(|(_, v)| v["kind"] != "image")
            {
                break;
            }
            if let Some(found) = q.find(&stored[..stored.len() - n]) {
                hit = Some(found);
                reload = &stored[stored.len() - n..];
                break;
            }
        }
    }
    let (score, _, mut anchor) = hit?;
    if !reload.is_empty() {
        let following = view
            .iter()
            .enumerate()
            .skip(anchor + 1)
            .filter(|(_, v)| v["side"] != "center")
            .take(reload.len())
            .collect::<Vec<_>>();
        if following.len() != reload.len()
            || !following.iter().zip(reload).all(|((_, m), (_, r))| {
                m["kind"] == "image"
                    && m["side"] == r["side"]
                    && (r["side"] == "right"
                        || norm_name(s(m, "sender")) == norm_name(s(r, "sender")))
            })
        {
            return None;
        }
        changes.reloaded.extend(
            following.iter().zip(reload).filter_map(|((_, m), (_, r))| {
                Some((r["id"].as_i64()?, s(m, "fingerprint").into()))
            }),
        );
        anchor = following.last()?.0;
    }
    let trailing = tail
        .iter()
        .take_while(|r| r["side"] == "center")
        .collect::<Vec<_>>();
    for r in trailing.iter().rev() {
        if anchor + 1 < view.len() && same(view[anchor + 1], r) {
            anchor += 1;
        }
    }
    Some((score, anchor))
}
pub fn anchor(
    view: &[Value],
    tail: &[Value],
    at: &str,
    ack: &str,
    single: bool,
    context: bool,
    changes: &mut Changes,
) -> Option<usize> {
    let visible = view.iter().collect::<Vec<_>>();
    let mut selected_changes = Changes::default();
    let mut best = sequence(
        &visible,
        tail,
        at,
        ack,
        single,
        context,
        &mut selected_changes,
    );
    for field in ["previous_observations", "previous_upright_observations"] {
        if !view.iter().any(|v| v["extra"].get(field).is_some()) {
            continue;
        }
        let mut owners = vec![];
        let mut old_view = vec![];
        for (i, m) in view.iter().enumerate() {
            let prior = m["extra"][field]
                .as_array()
                .map(|v| v.iter().collect())
                .unwrap_or_else(|| old(m));
            for v in prior {
                owners.push(i);
                old_view.push(v);
            }
        }
        let mut candidate_changes = Changes::default();
        if let Some((score, idx)) = sequence(
            &old_view,
            tail,
            at,
            ack,
            single,
            context,
            &mut candidate_changes,
        ) {
            let mapped = owners[idx];
            if best.is_none_or(|(c, j)| score > c || score == c && mapped < j) {
                best = Some((score, mapped));
                selected_changes = candidate_changes;
            }
        }
    }
    changes.recalled.extend(selected_changes.recalled);
    changes.reloaded.extend(selected_changes.reloaded);
    best.map(|(_, i)| i)
}
