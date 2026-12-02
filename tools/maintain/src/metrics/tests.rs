use super::*;
const FIXTURE: &str = r#"
ALTER TABLE events ADD COLUMN question_id INTEGER;
ALTER TABLE events ADD COLUMN group_name TEXT;
INSERT INTO questions(id,group_name,student,status,created_at,updated_at,kind,ack_state,attempts,sent_at,ack_at,check_note) VALUES
(1,'正式1群','学生1','SENT','2026-11-30T19:10:00+09:00',1796033400.0,'阅读理解','SENT',0,'2026-11-30T19:20:00+09:00',1796033600.0,'讲解与汇总相符：21B'),
(2,'正式1群','学生2','SENT','2026-11-30T19:30:00+09:00',1796034600.0,'完形填空','SENT',2,'2026-11-30T19:45:00+09:00',1796034800.0,'讲解与汇总相符：1A'),
(3,'正式1群','学生3','SENT','2026-11-30T20:00:00+09:00',1796036400.0,'语法填空','SENT',0,'2026-11-30T20:12:00+09:00',1796036600.0,''),
(4,'正式1群','学生4','SENT','2026-11-30T20:30:00+09:00',1796038200.0,'应用文','SENT',0,'2026-11-30T22:00:00+09:00',1796038400.0,''),
(5,'正式1群','学生5','HUMAN','2026-11-30T21:00:00+09:00',1796040000.0,'阅读理解','SKIPPED',0,NULL,NULL,''),
(6,'正式1群','学生6','FAILED','2026-11-30T21:10:00+09:00',1796040600.0,'七选五','PENDING',6,NULL,NULL,''),
(7,'正式1群','学生7','IGNORED','2026-11-30T21:15:00+09:00',1796040900.0,NULL,'PENDING',0,NULL,NULL,'');
INSERT INTO events(at,level,text,question_id,group_name) VALUES
('2026-11-30T20:03:00+09:00','WARN','搜题结果不可信，继续作答',3,'正式1群'),
('2026-11-30T20:40:00+09:00','ERROR','工作进程意外退出，准备重启',NULL,NULL),
('2026-11-30T20:40:15+09:00','INFO','工作进程已自动重启',NULL,NULL),
('2026-11-30T21:12:00+09:00','ERROR','题目 #6 已标记失败：网络超时',6,'正式1群'),
('2026-11-30T22:00:00+09:00','INFO','正式1群：已把回答发给 学生4',4,'正式1群');
"#;

#[test]
fn migrated_seven_outcomes_cost_slas_reviews_and_baseline() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let home = dir.path();
    let db = home.join("test.db");
    let c = Connection::open(&db)?;
    c.execute_batch(include_str!("../../../../rust/src/schema.sql"))?;
    c.execute_batch(FIXTURE)?;
    drop(c);
    fs::write(
        home.join("config.json"),
        r#"{"duty_hours":"19:00-08:00","weekend_duty_start":"11:00","duty_timezone":"Asia/Tokyo","ack_deadline_minutes":15,"answer_deadline_minutes":60}"#,
    )?;
    fs::write(
        home.join("usage-2026-11.jsonl"),
        r#"{"at":1796033700,"question_id":1,"provider":"deepseek","purpose":"answer","model":"deepseek-reasoner","prompt":2000,"hit":1000,"miss":1000,"output":500,"reasoning":200}
{"at":1796033710,"question_id":1,"provider":"ollama","purpose":"intent","model":"qwen3.5:9b"}
{"at":1796040700,"question_id":6,"provider":"deepseek","purpose":"answer","model":"deepseek-reasoner","prompt":1000,"output":100,"reasoning":50}"#,
    )?;
    let mut o = Options {
        db: db.clone(),
        pricing: Some(crate::common::root().join("tools/pricing.example.json")),
        source: Some("synthetic_test".into()),
        ..Default::default()
    };
    let raw = fs::read(&db)?;
    let r = collect(&o)?;
    assert_eq!(raw, fs::read(&db)?);
    let k = &r["kpis"];
    let acc = &k["true_accuracy"];
    assert_eq!(acc["status"], "unknown");
    assert!(acc["rate"].is_null());
    assert_eq!(
        acc["auxiliary_model_self_check"]["tickets_with_clean_check_note"],
        2
    );
    assert!(r["scope"]["provenance_warning"].is_string());
    let aut = &k["autonomous_completion"];
    assert_eq!(aut["valid_tickets_due"], 6);
    assert_eq!(aut["autonomous_within_sla"], 3);
    assert_eq!(aut["rate"], 0.5);
    for code in [
        "normal_autonomous",
        "retried_autonomous",
        "degraded_autonomous",
        "human_takeover",
        "abandoned_or_rejected",
        "completed_late",
    ] {
        assert_eq!(aut["breakdown"][code], 1);
    }
    let c = &k["cost_per_ticket"];
    assert_eq!(c["billing_basis"], "estimated");
    assert_eq!(c["cloud_calls"], 2);
    assert_eq!(c["local_inference"]["calls"], 1);
    assert_eq!(c["failed_ticket_consumption"]["calls"], 1);
    assert!(c["avg_direct_cost_per_completed_ticket"].as_f64().unwrap() > 0.);
    let rel = &k["continuous_fault_free_runtime"];
    assert_eq!(rel["duty_schedule_basis"], "configured_shift");
    assert!(rel["duty_schedule_warning"].is_null());
    for (field, value) in [("business_fault_count", 2), ("auto_recovered_faults", 1)] {
        assert_eq!(rel[field], value);
    }
    assert_eq!(rel["fault_breakdown"]["system_outage_faults"], 1);
    assert_eq!(rel["fault_breakdown"]["ticket_terminal_failures"], 1);
    assert_eq!(rel["auto_recovery_success_rate"], 0.5);
    assert_eq!(rel["mttr_seconds"], 15.);
    assert_eq!(rel["ack_sla_rate"], 0.8);
    assert_eq!(rel["ack_sla_counts"]["skipped_before_ack"], 1);
    assert_eq!(rel["answer_sla_rate"], 0.6);
    assert_eq!(rel["e2e_latency_seconds"]["count"], 4);
    assert!(rel["e2e_latency_seconds"]["p95"].is_number());
    o.hours = Some("".into());
    o.missed = Some(2);
    let misses = collect(&o)?;
    assert_eq!(
        misses["kpis"]["autonomous_completion"]["valid_tickets_due"],
        8
    );
    assert_eq!(
        misses["kpis"]["autonomous_completion"]["missed_audit_status"],
        "audited_external_count_included"
    );
    let rel = &misses["kpis"]["continuous_fault_free_runtime"];
    assert_eq!(rel["duty_schedule_basis"], "unconfigured_24x7_fallback");
    assert!(rel["duty_schedule_warning"].is_string());
    assert_eq!(report::compare(&misses, &r)?["methodology_aligned"], false);
    o.hours = None;
    o.missed = None;
    let review = home.join("reviews.csv");
    fs::write(
        &review,
        "\u{feff}question_id,verdict,original_match_ok,ocr_ok,final_answer_ok,explanation_ok,error_category\n1,correct,yes,true,是,1,\n2,incorrect,false,true,false,false,\"wrong, option\"\n",
    )?;
    o.reviews = Some(review);
    let reviewed = collect(&o)?;
    let acc = &reviewed["kpis"]["true_accuracy"];
    assert_eq!(acc["status"], "measured");
    assert_eq!(acc["rate"], 0.5);
    assert_eq!(acc["sub_metrics"]["recognition_accuracy"], 1.);
    assert_eq!(acc["error_cause_distribution"]["wrong, option"], 1);
    let jsonl = home.join("reviews.jsonl");
    fs::write(
        &jsonl,
        concat!(
            "{\"question_id\":1,\"verdict\":\"correct\",\"original_match_ok\":true,\"ocr_ok\":true,\"final_answer_ok\":true,\"explanation_ok\":true}\n",
            "{\"question_id\":2,\"verdict\":\"incorrect\",\"original_match_ok\":false,\"ocr_ok\":true,\"final_answer_ok\":false,\"explanation_ok\":false,\"error_category\":\"wrong, option\"}\n"
        ),
    )?;
    o.reviews = Some(jsonl);
    assert_eq!(&collect(&o)?["kpis"]["true_accuracy"], acc);
    let comparison = report::compare(&reviewed, &r)?;
    assert_eq!(comparison["methodology_aligned"], true);
    assert_eq!(comparison["deltas"]["autonomous_completion_rate"], 0.);
    assert!(report::markdown(&reviewed).contains("50.00%"));
    assert!(
        open_readonly(&db)?
            .execute("DELETE FROM questions", [])
            .is_err()
    );
    Ok(())
}
