use super::*;
pub(super) fn compare(current: &Value, baseline: &Value) -> Result<Value> {
    let access = |r: &Value, path: &str| -> Result<Value> {
        r.pointer(path)
            .cloned()
            .ok_or_else(|| anyhow!("baseline report is missing {path}"))
    };
    let mut deltas = json!({});
    for (name, path) in [
        ("true_accuracy_rate", "/kpis/true_accuracy/rate"),
        (
            "autonomous_completion_rate",
            "/kpis/autonomous_completion/rate",
        ),
        (
            "avg_direct_cost_per_completed_ticket",
            "/kpis/cost_per_ticket/avg_direct_cost_per_completed_ticket",
        ),
        (
            "current_fault_free_duty_hours",
            "/kpis/continuous_fault_free_runtime/current_fault_free_duty_hours",
        ),
        (
            "e2e_p95_seconds",
            "/kpis/continuous_fault_free_runtime/e2e_latency_seconds/p95",
        ),
    ] {
        deltas[name] = json!(
            access(current, path)?
                .as_f64()
                .zip(access(baseline, path)?.as_f64())
                .map(|(a, b)| round(a - b, 4))
        );
    }
    Ok(
        json!({"methodology_aligned":current["scope"]["exclude_test_groups"]==baseline["scope"]["exclude_test_groups"] && current["kpis"]["autonomous_completion"]["sla_config"]==baseline["kpis"]["autonomous_completion"]["sla_config"],"baseline_generated_at":baseline["generated_at"],"deltas":deltas}),
    )
}
fn display(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        Value::Bool(b) => (if *b { "True" } else { "False" }).into(),
        _ => v.to_string(),
    }
}
fn pct(v: &Value) -> String {
    v.as_f64()
        .map_or_else(|| "未知".into(), |n| format!("{:.2}%", n * 100.))
}
fn amount(v: &Value, suffix: &str) -> String {
    if v.is_null() {
        "未知".into()
    } else {
        format!("{}{suffix}", display(v))
    }
}
fn inline_json(v: &Value) -> String {
    let pairs = v
        .as_object()
        .into_iter()
        .flatten()
        .map(|(k, v)| format!("{}: {}", json!(k), v))
        .collect::<Vec<_>>()
        .join(", ");
    format!("{{{pairs}}}")
}
pub(super) fn markdown(report: &Value) -> String {
    let k = &report["kpis"];
    let scope = &report["scope"];
    let acc = &k["true_accuracy"];
    let aut = &k["autonomous_completion"];
    let cost = &k["cost_per_ticket"];
    let rel = &k["continuous_fault_free_runtime"];
    let mut lines = vec![
        "# Answer Autopilot 量化业务评估报告".to_owned(),
        "".to_owned(),
        format!("- 生成时间：`{}`", display(&report["generated_at"])),
        format!(
            "- 数据来源：`{}`（来源类型：`{}`，工单 {} 条，事件 {} 条，排除测试群：`{}`）",
            display(&scope["db_source"]),
            display(&scope["source_kind"]),
            display(&scope["total_questions_in_scope"]),
            display(&scope["total_events_in_scope"]),
            display(&scope["exclude_test_groups"])
        ),
        format!("- 统计声明：{}", display(&report["methodology_note"])),
    ];
    if scope["provenance_warning"].is_string() {
        lines.push(format!(
            "- **来源警告**：{}",
            display(&scope["provenance_warning"])
        ));
    }
    if rel["duty_schedule_warning"].is_string() {
        lines.push(format!(
            "- **值守口径提示**：`{}` — {}",
            display(&rel["duty_schedule_basis"]),
            display(&rel["duty_schedule_warning"])
        ));
    }
    lines.extend(["".to_owned(),"## 四项核心业务指标总览".to_owned(),"".to_owned(),"| 核心指标 | 当前值 | 状态 / 备注 |".to_owned(),"| --- | --- | --- |".to_owned(),format!("| 1. 真实答疑正确率 | **{}** | `{}`（独立抽检 {} 单，覆盖率 {}） |",pct(&acc["rate"]),display(&acc["status"]),display(&acc["reviewed_tickets"]),pct(&acc["sampling_coverage"])),format!("| 2. 无人干预完成率（时限内） | **{}** | {} / {} 有效结案工单（忽略非问题 {}，在途 {}） |",pct(&aut["rate"]),display(&aut["autonomous_within_sla"]),display(&aut["valid_tickets_due"]),display(&aut["ignored_non_questions"]),display(&aut["open_in_flight_excluded_from_closed_denominator"])),format!("| 3. 单工单平均直接成本 | **{}** | `{}`（云端调用 {} 次，缓存命中 {}，本地推理 {} 次单列） |",amount(&cost["avg_direct_cost_per_completed_ticket"],""),display(&cost["billing_basis"]),display(&cost["cloud_calls"]),pct(&cost["prompt_cache_hit_rate"]),display(&cost["local_inference"]["calls"])),format!("| 4. 有效值守连续无故障时长 | **{}** | 窗口内最长 {} / 总值守 {}（口径：`{}`），业务故障 {} 次 |",amount(&rel["current_fault_free_duty_hours"]," h"),amount(&rel["longest_fault_free_duty_hours"]," h"),amount(&rel["total_effective_duty_hours"]," h"),display(&rel["duty_schedule_basis"]),display(&rel["business_fault_count"])),"".to_owned(),"## 无人干预完成率明细".to_owned(),"".to_owned(),"| 分类 | 数量 |".to_owned(),"| --- | --- |".to_owned(),format!("| 正常自主完成（时限内） | {} |",display(&aut["breakdown"]["normal_autonomous"])),format!("| 自动重试后完成（时限内） | {} |",display(&aut["breakdown"]["retried_autonomous"])),format!("| 自动降级后完成（时限内） | {} |",display(&aut["breakdown"]["degraded_autonomous"])),format!("| 人工接管完成 | {} |",display(&aut["breakdown"]["human_takeover"])),format!("| 超时完成 | {} |",display(&aut["breakdown"]["completed_late"])),format!("| 失败 / 放弃 / 跳过 | {}（失败 {}，跳过 {}） |",display(&aut["breakdown"]["abandoned_or_rejected"]),display(&aut["abandoned_detail"]["failed"]),display(&aut["abandoned_detail"]["skipped"])),format!("| 外部抽核漏单 | {}（日志告警事件 {}；状态：`{}`） |",if aut["breakdown"]["missed_audited"].is_null() {"未抽核".into()} else {display(&aut["breakdown"]["missed_audited"])},display(&aut["breakdown"]["missed_events"]),display(&aut["missed_audit_status"])),"".to_owned(),"## 时效与可靠性明细".to_owned(),"".to_owned(),format!("- 接收（回“收到”）SLA 达成率：{}（{}/{}，免发收到 {}，时限 {} min）",pct(&rel["ack_sla_rate"]),display(&rel["ack_sla_counts"]["met"]),display(&rel["ack_sla_counts"]["eligible"]),display(&rel["ack_sla_counts"]["skipped_before_ack"]),display(&aut["sla_config"]["ack_deadline_minutes"])),format!("- 解答 SLA 达成率（含失败单）：{}（{}/{}，时限 {} min）",pct(&rel["answer_sla_rate"]),display(&rel["answer_sla_counts"]["met"]),display(&rel["answer_sla_counts"]["eligible_including_failed"]),display(&aut["sla_config"]["answer_deadline_minutes"])),format!("- 端到端处理耗时（n={}）：P50 = {}，P95 = {}",display(&rel["e2e_latency_seconds"]["count"]),amount(&rel["e2e_latency_seconds"]["p50"]," s"),amount(&rel["e2e_latency_seconds"]["p95"]," s")),format!("- 故障分类：`{}`",inline_json(&rel["fault_breakdown"])),format!("- 自动恢复成功率：{}（{}/{}），平均恢复时间 MTTR = {}，当前积压 = {}",pct(&rel["auto_recovery_success_rate"]),display(&rel["auto_recovered_faults"]),display(&rel["business_fault_count"]),amount(&rel["mttr_seconds"]," s"),display(&rel["current_backlog"])),"".to_owned()]);
    if report.get("comparison").is_some() {
        let cmp_d = &report["comparison"];
        lines.extend([
            "## 基线前后对照".to_owned(),
            "".to_owned(),
            format!(
                "- 口径一致：`{}`（对比基线时间：`{}`）",
                display(&cmp_d["methodology_aligned"]),
                display(&cmp_d["baseline_generated_at"])
            ),
            format!("- 指标变化：`{}`", inline_json(&cmp_d["deltas"])),
            "".to_owned(),
        ]);
    }
    lines.join("\n")
}
