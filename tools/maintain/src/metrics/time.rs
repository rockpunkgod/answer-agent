use super::*;
use chrono::{Datelike, Days, Duration, NaiveDate, NaiveDateTime, NaiveTime, TimeZone};

pub(super) type Moment = DateTime<chrono::FixedOffset>;
pub(super) fn timezone(cfg: &Value) -> Tz {
    string(cfg, "duty_timezone", "Asia/Tokyo")
        .parse()
        .unwrap_or(chrono_tz::Asia::Tokyo)
}
fn local(tz: Tz, n: NaiveDateTime) -> Option<Moment> {
    // ZoneInfo defaults to the earlier fold, using the preceding offset across a spring gap.
    if let Some(dt) = tz.from_local_datetime(&n).earliest() {
        return Some(dt.fixed_offset());
    }
    let before = tz
        .from_local_datetime(&n.checked_sub_signed(Duration::hours(24))?)
        .earliest()?;
    before
        .fixed_offset()
        .timezone()
        .from_local_datetime(&n)
        .single()
}
pub(super) fn timestamp(v: &Value, tz: Tz) -> Option<Moment> {
    if let Some(n) = v.as_f64().filter(|n| *n > 0.0) {
        let dt = DateTime::from_timestamp_micros((n * 1_000_000.).round() as i64)?;
        return Some(dt.with_timezone(&tz).fixed_offset());
    }
    let s = v.as_str()?.trim().replace(' ', "T");
    if let Ok(t) = DateTime::parse_from_rfc3339(&s) {
        return Some(t);
    }
    for fmt in ["%Y-%m-%dT%H:%M:%S%.f%z", "%Y-%m-%dT%H:%M%z"] {
        if let Ok(t) = DateTime::parse_from_str(&s, fmt) {
            return Some(t);
        }
    }
    let naive = NaiveDateTime::parse_from_str(&s, "%Y-%m-%dT%H:%M:%S%.f")
        .ok()
        .or_else(|| NaiveDateTime::parse_from_str(&s, "%Y-%m-%dT%H:%M").ok())
        .or_else(|| {
            NaiveDate::parse_from_str(&s, "%Y-%m-%d")
                .ok()?
                .and_hms_opt(0, 0, 0)
        })?;
    local(tz, naive)
}
pub(super) fn iso(dt: Moment) -> String {
    dt.to_rfc3339_opts(
        if dt.timestamp_subsec_micros() == 0 {
            chrono::SecondsFormat::Secs
        } else {
            chrono::SecondsFormat::Micros
        },
        false,
    )
}
fn hm(s: &str) -> Option<NaiveTime> {
    let (h, m) = s.trim().split_once(':')?;
    NaiveTime::from_hms_opt(h.trim().parse().ok()?, m.trim().parse().ok()?, 0)
}
pub(super) struct Duty {
    zone: Tz,
    shift: Option<(NaiveTime, NaiveTime, NaiveTime)>,
    test: bool,
}
impl Duty {
    pub(super) fn new(cfg: &Value) -> Self {
        let test = cfg["test_mode"].as_bool() == Some(true);
        let shift = cfg["duty_hours"]
            .as_str()
            .and_then(|s| s.split_once('-'))
            .and_then(|(a, b)| {
                let start = hm(a)?;
                Some((
                    start,
                    hm(b)?,
                    cfg["weekend_duty_start"]
                        .as_str()
                        .and_then(hm)
                        .unwrap_or(start),
                ))
            });
        Self {
            zone: timezone(cfg),
            shift,
            test,
        }
    }
    pub(super) fn basis(&self) -> (&'static str, Option<&'static str>) {
        if self.test {
            (
                "test_mode_24x7",
                Some("test_mode=true，按 24×7 计算值守时长"),
            )
        } else if self.shift.is_some() {
            ("configured_shift", None)
        } else {
            (
                "unconfigured_24x7_fallback",
                Some(
                    "config.json 未配置有效 duty_hours，当前按 24×7 自然跨度折算；如需按真实班次核算请传入 --duty-hours",
                ),
            )
        }
    }
    pub(super) fn intervals(&self, a: Moment, b: Moment) -> Vec<(NaiveDateTime, NaiveDateTime)> {
        let (a, b) = (
            a.with_timezone(&self.zone).naive_local(),
            b.with_timezone(&self.zone).naive_local(),
        );
        if b <= a {
            return vec![];
        }
        let Some((start, end, weekend)) = self.shift.filter(|_| !self.test) else {
            return vec![(a, b)];
        };
        let mut v = vec![];
        let mut day = a.date().pred_opt().unwrap_or(a.date());
        while day <= b.date() {
            let opens = day.and_time(if day.weekday().number_from_monday() >= 6 {
                weekend
            } else {
                start
            });
            let Some(close_day) = day.checked_add_days(Days::new(u64::from(opens.time() >= end)))
            else {
                break;
            };
            let range = (opens.max(a), close_day.and_time(end).min(b));
            if range.1 > range.0 {
                v.push(range);
            }
            let Some(next) = day.succ_opt() else {
                break;
            };
            day = next;
        }
        v
    }
    pub(super) fn seconds(
        &self,
        a: Moment,
        b: Moment,
        intervals: &[(NaiveDateTime, NaiveDateTime)],
    ) -> f64 {
        let (a, b) = (
            a.with_timezone(&self.zone).naive_local(),
            b.with_timezone(&self.zone).naive_local(),
        );
        intervals
            .iter()
            .map(|(lo, hi)| {
                ((*hi).min(b) - (*lo).max(a))
                    .num_microseconds()
                    .unwrap_or(0)
                    .max(0) as f64
                    / 1e6
            })
            .sum()
    }
}
