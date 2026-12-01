//! Local shift boundaries, including weekends that continue past midnight.
use crate::config::Settings;
use chrono::{DateTime, Datelike, Days, NaiveTime, Utc};
use chrono_tz::Tz;
use serde_json::Value;

pub fn group_on(settings: &Settings, group: &Value) -> bool {
    if settings.values["test_mode"] == true {
        group["name"].as_str()
            == Some(
                settings.values["test_group"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .unwrap_or("测试"),
            )
    } else {
        group["enabled"].as_i64().is_some_and(|i| i != 0) || group["enabled"] == true
    }
}
fn hm(value: &str) -> Option<NaiveTime> {
    let (h, m) = value.trim().split_once(':')?;
    if h.len() > 2 || m.len() > 2 {
        return None;
    }
    NaiveTime::from_hms_opt(h.parse().ok()?, m.parse().ok()?, 0)
}
pub fn in_duty(settings: &Settings, moment: DateTime<Utc>) -> bool {
    let spec = settings.values["duty_hours"].as_str().unwrap_or("").trim();
    if settings.values["test_mode"] == true || spec.is_empty() {
        return true;
    }
    let Some((start, end)) = spec
        .split_once('-')
        .and_then(|(a, b)| Some((hm(a)?, hm(b)?)))
    else {
        return true;
    };
    let Ok(tz) = settings.values["duty_timezone"]
        .as_str()
        .unwrap_or("")
        .parse::<Tz>()
    else {
        return true;
    };
    let weekend = settings.values["weekend_duty_start"]
        .as_str()
        .and_then(hm)
        .unwrap_or(start);
    let local = moment.with_timezone(&tz).naive_local();
    let today = local.date();
    [Some(today), today.pred_opt()]
        .into_iter()
        .flatten()
        .any(|day| {
            let opens = if day.weekday().number_from_monday() >= 6 {
                weekend
            } else {
                start
            };
            let closes = if opens >= end {
                day.checked_add_days(Days::new(1))
            } else {
                Some(day)
            };
            closes.is_some_and(|date| day.and_time(opens) <= local && local < date.and_time(end))
        })
}
