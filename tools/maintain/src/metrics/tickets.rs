use super::*;
const OPEN: &[&str] = &[
    "COLLECTING",
    "READY",
    "CLASSIFYING",
    "NEEDS_CONTEXT",
    "CLASSIFIED",
    "ANSWERING",
    "ANSWERED",
    "SENDING",
];
const DEGRADED: &[&str] = &[
    "搜题结果不可信",
    "搜题服务不可用",
    "看图判对错",
    "原图清点",
    "作文模型未能读取",
    "本地意图判断不可用",
    "本地解析学生原话不可用",
    "写重发话术失败",
    "改用备用办法",
    "改用文字识别",
];
const RETRIES: &[&str] = &["秒后重试", "发送出错", "回“收到”失败", "重试"];
const HUMAN: &[&str] = &[
    "老师已人工",
    "标为人工已答",
    "请在工作台",
    "人工修改",
    "已保存修改",
];
pub(super) fn has(s: &str, p: &[&str]) -> bool {
    p.iter().any(|p| s.contains(p))
}
#[derive(Default)]
pub(super) struct Tickets {
    pub completed: BTreeSet<i64>,
    pub failed: BTreeSet<i64>,
    pub latency: Vec<f64>,
    pub ack_eligible: i64,
    pub ack_met: i64,
    pub ack_skipped: i64,
    pub answer_eligible: i64,
    pub answer_met: i64,
    pub backlog: i64,
    pub human: i64,
    pub report: Value,
}
pub(super) fn classify(
    qs: &[Value],
    events: &[Value],
    kv: &Value,
    cfg: &Value,
    zone: Tz,
    duty: &time::Duty,
    audited: Option<i64>,
) -> Tickets {
    let ack_minutes = num(&cfg["ack_deadline_minutes"])
        .filter(|n| *n != 0.)
        .unwrap_or(15.);
    let answer_minutes = num(&cfg["answer_deadline_minutes"])
        .filter(|n| *n != 0.)
        .unwrap_or(60.);
    let mut by_id = BTreeMap::<i64, Vec<&str>>::new();
    for ev in events {
        if let Some(n) = num(&ev["question_id"]) {
            by_id
                .entry(n as i64)
                .or_default()
                .push(string(ev, "text", ""));
        }
    }
    let audited = audited.filter(|n| *n >= 0);
    let mut breakdown = json!({"normal_autonomous":0,"retried_autonomous":0,"degraded_autonomous":0,"human_takeover":0,"completed_late":0,"abandoned_or_rejected":0,"missed_events":events.iter().filter(|ev|string(ev,"text","").contains("请留意是否漏收")).count(),"missed_audited":audited});
    let mut t = Tickets::default();
    let (mut ignored, mut guidance, mut skipped) = (0, 0, 0);
    for q in qs {
        let id = integer(&q["id"]);
        let status = string(q, "status", "");
        if status == "IGNORED" {
            ignored += 1;
            continue;
        }
        if OPEN.contains(&status) {
            t.backlog += 1;
            continue;
        }
        let reset = &kv[format!("deadline_from:{id}")];
        let base = timestamp(&q["created_at"], zone)
            .max(reset.as_f64().and_then(|_| timestamp(reset, zone)));
        if let Some(base) = base {
            match string(q, "ack_state", "") {
                "SENT" => {
                    t.ack_eligible += 1;
                    if q["ack_at"]
                        .as_f64()
                        .and_then(|_| timestamp(&q["ack_at"], zone))
                        .is_some_and(|v| seconds(v, base) <= ack_minutes * 60.)
                    {
                        t.ack_met += 1;
                    }
                }
                "FAILED" => t.ack_eligible += 1,
                "PENDING" | "DUE" if matches!(status, "FAILED" | "SKIPPED") => t.ack_eligible += 1,
                "SKIPPED" => t.ack_skipped += 1,
                _ => {}
            }
        }
        match status {
            "HUMAN" => {
                inc(&mut breakdown, "human_takeover", 1);
                continue;
            }
            "FAILED" => {
                t.failed.insert(id);
                t.answer_eligible += 1;
                inc(&mut breakdown, "abandoned_or_rejected", 1);
                continue;
            }
            "SENT" => {}
            _ => {
                if status == "SKIPPED" {
                    skipped += 1;
                }
                inc(&mut breakdown, "abandoned_or_rejected", 1);
                continue;
            }
        }
        t.completed.insert(id);
        if matches!(string(q, "kind", ""), "请先批改" | "确认批改") {
            guidance += 1;
        }
        let elapsed = base
            .zip(timestamp(&q["sent_at"], zone))
            .map(|(a, b)| seconds(b, a).max(0.));
        if let Some(s) = elapsed {
            t.latency.push(s);
            t.answer_eligible += 1;
        }
        let matches = |needles: &[&str]| {
            by_id
                .get(&id)
                .is_some_and(|v| v.iter().any(|s| has(s, needles)))
        };
        let late = kv.get(format!("late:{id}")).is_some()
            || matches(&["还没答完（时限"])
            || elapsed.is_some_and(|s| s > answer_minutes * 60.);
        if !late && elapsed.is_some() {
            t.answer_met += 1;
        }
        let outcome = if matches(HUMAN) {
            "human_takeover"
        } else if late {
            "completed_late"
        } else if matches(DEGRADED) {
            "degraded_autonomous"
        } else if integer(&q["attempts"]) > 0 || matches(RETRIES) {
            "retried_autonomous"
        } else {
            "normal_autonomous"
        };
        inc(&mut breakdown, outcome, 1);
    }
    let n = |k: &str| integer(&breakdown[k]);
    let automatic = n("normal_autonomous") + n("retried_autonomous") + n("degraded_autonomous");
    t.human = n("human_takeover");
    let due = automatic
        + t.human
        + n("completed_late")
        + n("abandoned_or_rejected")
        + audited.unwrap_or(0);
    t.report = json!({"rate":ratio(automatic,due),"autonomous_within_sla":automatic,"valid_tickets_due":due,"open_in_flight_excluded_from_closed_denominator":t.backlog,"ignored_non_questions":ignored,"guidance_only_completed":guidance,
        "breakdown":breakdown,"abandoned_detail":{"failed":t.failed.len(),"skipped":skipped},"missed_audit_status":if audited.is_some(){"audited_external_count_included"}else{"events_only_unobserved_external_gap"},
        "sla_config":{"ack_deadline_minutes":ack_minutes,"answer_deadline_minutes":answer_minutes,"duty_hours":string(cfg,"duty_hours",""),"weekend_duty_start":string(cfg,"weekend_duty_start",""),"duty_timezone":string(cfg,"duty_timezone","Asia/Tokyo"),"duty_schedule_basis":duty.basis().0}});
    t
}
