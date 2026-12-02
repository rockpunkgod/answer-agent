use super::tickets::{Tickets, has};
use super::*;
const OUTAGES: &[&str] = &[
    "DEEPSEEK_API_KEY_MISSING",
    "HTTP_401",
    "HTTP_402",
    "窗口任务出错",
    "工作进程意外退出",
    "没有心跳",
    "工作进程启动失败",
    "仍起不来",
    "搜题服务不可用",
];
const BUSINESS: &[&str] = &["已标记失败", "还没答完（时限", "请在工作台", "作文单元"];
const RECOVERY: &[&str] = &["已自动重启", "已强制重启", "恢复正常", "服务已恢复"];
fn percentile(values: &[f64], p: f64) -> Option<f64> {
    let mut v = values.to_vec();
    if v.is_empty() {
        return None;
    }
    v.sort_by(f64::total_cmp);
    let rank = p * (v.len() - 1) as f64;
    let lower = v[rank.floor() as usize];
    Some(round(
        lower + (v[rank.ceil() as usize] - lower) * rank.fract(),
        2,
    ))
}
pub(super) fn reliability(
    qs: &[Value],
    events: &[Value],
    t: &Tickets,
    zone: Tz,
    duty: &time::Duty,
    since: Option<Moment>,
    until: Option<Moment>,
) -> Value {
    let timeline: Vec<_> = events
        .iter()
        .filter_map(|ev| Some((timestamp(&ev["at"], zone)?, ev)))
        .collect();
    let times = timeline
        .iter()
        .map(|(at, _)| *at)
        .chain(qs.iter().filter_map(|q| timestamp(&q["created_at"], zone)));
    let (start, end) = (
        since.or_else(|| times.clone().min()),
        until.or_else(|| times.max()),
    );
    let mut breakdown = json!({"system_outage_faults":0,"ticket_terminal_failures":0,"sla_breach_errors":0,"other_errors":0});
    let mut faults = vec![];
    let mut recovery = vec![];
    for (n, (at, ev)) in timeline.iter().enumerate() {
        let text = string(ev, "text", "");
        let system = has(text, OUTAGES);
        if !string(ev, "level", "").eq_ignore_ascii_case("ERROR") && !system && !has(text, BUSINESS)
        {
            continue;
        }
        let kind = if text.contains("已标记失败") {
            "ticket_terminal_failures"
        } else if text.contains("还没答完（时限") {
            "sla_breach_errors"
        } else if system {
            "system_outage_faults"
        } else {
            "other_errors"
        };
        inc(&mut breakdown, kind, 1);
        faults.push(*at);
        if kind == "sla_breach_errors" {
            continue;
        }
        let id = &ev["question_id"];
        if let Some((when, _)) = timeline[n + 1..].iter().find(|(_, ev)| {
            let s = string(ev, "text", "");
            let info = string(ev, "level", "").eq_ignore_ascii_case("INFO");
            if kind == "system_outage_faults" {
                has(s, RECOVERY) || info && (s.contains("已把回答发给") || s.contains("恢复"))
            } else if !id.is_null() {
                ev["question_id"] == *id
                    && info
                    && s.contains("已把回答发给")
                    && t.completed.contains(&integer(id))
            } else {
                has(s, RECOVERY)
            }
        }) {
            recovery.push(seconds(*when, *at).max(0.));
        }
    }
    let (mut longest, mut current, mut total) = (None, None, None);
    if let Some((a, b)) = start.zip(end).filter(|(a, b)| b > a) {
        let intervals = duty.intervals(a, b);
        total = Some(round(duty.seconds(a, b, &intervals) / 3600., 2));
        let mut begin = a;
        let mut peak = 0.0_f64;
        for next in faults.iter().copied().chain(std::iter::once(b)) {
            let length = duty.seconds(begin, next, &intervals);
            peak = peak.max(length);
            current = Some(round(length / 3600., 2));
            begin = next;
        }
        longest = Some(round(peak / 3600., 2));
    }
    let (basis, warning) = duty.basis();
    json!({"note":"按有效值守时段统计业务无故障时长，区分进程存活与业务正常","duty_schedule_basis":basis,"duty_schedule_warning":warning,
        "window_start":start.map(time::iso),"window_end":end.map(time::iso),"total_effective_duty_hours":total,"current_fault_free_duty_hours":current,"longest_fault_free_duty_hours":longest,
        "business_fault_count":faults.len(),"fault_breakdown":breakdown,"auto_recovered_faults":recovery.len(),"auto_recovery_success_rate":ratio(recovery.len() as i64,faults.len() as i64),"mttr_seconds":(!recovery.is_empty()).then(||round(recovery.iter().sum::<f64>()/recovery.len() as f64,2)),
        "human_interventions":t.human,"current_backlog":t.backlog,"ack_sla_rate":ratio(t.ack_met,t.ack_eligible),"ack_sla_counts":{"met":t.ack_met,"eligible":t.ack_eligible,"skipped_before_ack":t.ack_skipped},"answer_sla_rate":ratio(t.answer_met,t.answer_eligible),
        "answer_sla_counts":{"met":t.answer_met,"eligible_including_failed":t.answer_eligible,"sent_within_sla":t.answer_met,"sent_with_latency":t.latency.len()},"e2e_latency_seconds":{"count":t.latency.len(),"p50":percentile(&t.latency,0.50),"p95":percentile(&t.latency,0.95)}})
}
