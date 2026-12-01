use answer_autopilot::{
    brain::turns,
    intake::{StudentMessage, record_student},
    local_intent::{LocalModel, classify},
    store::{Store, rows},
};
use rusqlite::params;
use serde_json::{Value, json};
use std::time::Duration;

#[test]
fn fs_ticket_006_verified_reply_preserves_choice_disputes_and_questions() {
    struct RecordedIntent(usize);
    impl LocalModel for RecordedIntent {
        fn model(&self) -> &str {
            "fixture"
        }

        fn chat(
            &self,
            _: &Value,
            _: Option<Duration>,
            _: Option<Duration>,
        ) -> Result<Value, String> {
            Ok(json!({"done":true,"message":{"content":json!({"category":self.0}).to_string()}}))
        }
    }

    let payload = |words: &str, source: &str| {
        json!({
            "history": [{"id":1,"status":"SENT","targets":"12","answer":"第12空用 walk。"}],
            "parts": [{
                "kind":"text","text":words,"student_text":words,
                "quoted":{"source":source,"question_id":1,"text":"第12空用 walk。"}
            }]
        })
    };
    for (words, source, recorded, expected) in [
        ("老师这空选drive", "answer", 1, 6),
        ("老师为什么不选 drive？", "answer", 2, 6),
        ("老师这里可以用别的动词吗", "answer", 9, 2),
        ("好的谢谢老师", "answer", 7, 7),
        ("老师这空选drive", "student", 1, 1),
    ] {
        let p = payload(words, source);
        let fresh = classify(&p, &RecordedIntent(recorded), &Value::Null).unwrap();
        assert_eq!(fresh["category"], expected, "{words}");
        let old = json!({"category":recorded,"input_sha256":fresh["input_sha256"],"action":if recorded <= 6 {"PLAN"} else {"IGNORE"}});
        let reused = classify(&p, &RecordedIntent(recorded), &old).unwrap();
        assert_eq!(reused["category"], expected, "{words}");
        assert_eq!(
            reused["action"],
            if expected <= 6 { "PLAN" } else { "IGNORE" }
        );
        assert_eq!(reused["reused"], true);
    }
    let mut mixed = payload("老师这里可以用别的动词吗", "answer");
    mixed["parts"].as_array_mut().unwrap().push(json!({
        "kind":"text","text":"还有第13题帮我讲一下"
    }));
    let routed = classify(&mixed, &RecordedIntent(9), &Value::Null).unwrap();
    assert_eq!(routed["category"], 5);
    let reused = classify(&mixed, &RecordedIntent(9), &routed).unwrap();
    assert_eq!(reused["category"], 5);

    let q = json!({"student":"同学","history":[
        {"id":1,"status":"SENT","answer":"旧结论","summary":"12 B","parts":[
            {"id":3,"kind":"image","text":"印刷原题和上下文"}
        ]}
    ]});
    let t = json!({"quoted_reading":1,"images":[]});
    let evidence = turns::history(&q, &t, &[], false, false, 1, true);
    assert_eq!(evidence.len(), 1);
    assert_eq!(evidence[0]["role"], "user");
    assert!(
        evidence[0]["content"]
            .as_str()
            .unwrap()
            .contains("印刷原题和上下文")
    );
}

fn msg<'a>(group: &'a str, sender: &'a str, kind: &'a str, text: &'a str) -> StudentMessage<'a> {
    StudentMessage {
        group,
        sender,
        kind,
        text,
        image_path: (kind == "image").then_some("thumbs/synthetic_page.jpg"),
        fingerprint: text,
        quoted_json: None,
    }
}

#[test]
fn fs_ticket_001_consecutive_messages_merge_and_isolate_across_students_and_groups() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();

    let (q1, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "image", "img-hash-001"),
        false,
        1000.0,
        "2026-12-01T10:00:00+09:00",
    )
    .unwrap();
    let (q1_followup, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "text", "老师帮我讲一下第24题"),
        false,
        1015.0,
        "2026-12-01T10:00:15+09:00",
    )
    .unwrap();
    assert_eq!(
        q1, q1_followup,
        "same student consecutive messages must merge"
    );

    // Different student in same group gets a distinct ticket.
    let (q2, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生乙", "text", "我也想问第24题"),
        false,
        1020.0,
        "2026-12-01T10:00:20+09:00",
    )
    .unwrap();
    assert_ne!(q1, q2);

    // Same student name in a different group must never link to the first group's ticket.
    let (q3, _) = record_student(
        store.connection_mut(),
        &msg("测试2群", "学生甲", "text", "老师第24题"),
        false,
        1025.0,
        "2026-12-01T10:00:25+09:00",
    )
    .unwrap();
    assert_ne!(q1, q3);
}

#[test]
fn fs_ticket_002_supplement_during_answering_resets_stale_plan_while_bare_ack_does_not() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();

    let (qid, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "text", "帮看阅读A篇"),
        false,
        1000.0,
        "2026-12-01T10:00:00+09:00",
    )
    .unwrap();

    // Simulate ticket already answered before delivery starts.
    store
        .connection()
        .execute(
            "UPDATE questions SET status='ANSWERED', kind='阅读理解', answer='旧讲解', plan='[{\"type\":\"阅读理解\"}]', sent_segments=0 WHERE id=?",
            [qid],
        )
        .unwrap();

    // Bare acknowledgement must not reset the answered ticket.
    let (qid_ack, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "text", "好的谢谢老师"),
        false,
        1050.0,
        "2026-12-01T10:00:50+09:00",
    )
    .unwrap();
    assert_eq!(qid_ack, qid);
    let status: String = store
        .connection()
        .query_row("SELECT status FROM questions WHERE id=?", [qid], |r| {
            r.get(0)
        })
        .unwrap();
    assert_eq!(status, "ANSWERED");

    // Supplementing a new photo before send starts must reset back to COLLECTING and clear stale draft/plan.
    let (qid_img, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "image", "img-hash-002"),
        false,
        1080.0,
        "2026-12-01T10:01:20+09:00",
    )
    .unwrap();
    assert_eq!(qid_img, qid);
    let row = rows(
        store.connection(),
        "SELECT status, kind, answer, plan FROM questions WHERE id=?",
        [qid],
    )
    .unwrap()
    .pop()
    .unwrap();
    assert_eq!(row["status"], "COLLECTING");
    assert!(row["kind"].is_null());
    assert!(row["answer"].is_null());
    assert!(row["plan"].is_null());
}

#[test]
fn fs_ticket_003_local_intent_queues_text_review_without_discarding_in_progress_ticket() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();

    let (qid, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "image", "img-hash-001"),
        true,
        1000.0,
        "2026-12-01T10:00:00+09:00",
    )
    .unwrap();
    store
        .connection()
        .execute("UPDATE questions SET status='ANSWERING' WHERE id=?", [qid])
        .unwrap();

    // When local_intent=true, a text message arriving while ANSWERING queues review:{id} instead of clobbering status.
    let (qid_rev, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "text", "顺便也看下第25题"),
        true,
        1030.0,
        "2026-12-01T10:00:30+09:00",
    )
    .unwrap();
    assert_eq!(qid_rev, qid);
    let status: String = store
        .connection()
        .query_row("SELECT status FROM questions WHERE id=?", [qid], |r| {
            r.get(0)
        })
        .unwrap();
    assert_eq!(status, "ANSWERING");
    assert_eq!(
        store.get(&format!("review:{qid}")).unwrap(),
        Some(json!(["顺便也看下第25题"]))
    );
}

#[test]
fn fs_ticket_004_mid_send_supplement_interrupts_only_incomplete_ticket() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();

    let (qid, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "text", "只发了题号没发图"),
        false,
        1000.0,
        "2026-12-01T10:00:00+09:00",
    )
    .unwrap();
    store
        .connection()
        .execute("UPDATE questions SET status='SENDING' WHERE id=?", [qid])
        .unwrap();
    store
        .put(&format!("incomplete:{qid}"), &json!(true))
        .unwrap();

    // Student sends the missing photo mid-delivery -> sets interrupt:{id} on the same ticket.
    let (qid_supp, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "image", "img-hash-missing-page"),
        false,
        1120.0,
        "2026-12-01T10:02:00+09:00",
    )
    .unwrap();
    assert_eq!(qid_supp, qid);
    assert!(store.get(&format!("interrupt:{qid}")).unwrap().is_some());

    // If a SENDING ticket is NOT marked incomplete, a new message starts a new follow-up ticket cleanly.
    let (qid_complete, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生乙", "text", "完整题面"),
        false,
        1000.0,
        "2026-12-01T10:00:00+09:00",
    )
    .unwrap();
    store
        .connection()
        .execute(
            "UPDATE questions SET status='SENDING' WHERE id=?",
            [qid_complete],
        )
        .unwrap();
    let (qid_new, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生乙", "text", "另外再问一道作文"),
        false,
        1150.0,
        "2026-12-01T10:02:30+09:00",
    )
    .unwrap();
    assert_ne!(qid_new, qid_complete);
}

#[test]
fn fs_ticket_005_marks_confirmation_reopens_waiting_ticket_but_doubt_starts_fresh() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();

    let (qid, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "image", "img-marks"),
        false,
        1000.0,
        "2026-12-01T10:00:00+09:00",
    )
    .unwrap();
    store
        .connection()
        .execute(
            "UPDATE questions SET status='SENT', kind='确认批改', sent_segments=1 WHERE id=?",
            [qid],
        )
        .unwrap();

    // Doubtful reply ("还没改") must NOT blindly reopen as marks_confirmed.
    let (qid_doubt, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生甲", "text", "还没对答案呢"),
        false,
        1200.0,
        "2026-12-01T10:03:20+09:00",
    )
    .unwrap();
    assert_ne!(qid_doubt, qid);

    // Clean confirmation on a separate student's 确认批改 ticket reopens and marks confirmed.
    let (qid2, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生丙", "image", "img-marks-2"),
        false,
        1000.0,
        "2026-12-01T10:00:00+09:00",
    )
    .unwrap();
    store
        .connection()
        .execute(
            "UPDATE questions SET status='SENT', kind='确认批改', sent_segments=1 WHERE id=?",
            params![qid2],
        )
        .unwrap();
    let (qid2_confirm, _) = record_student(
        store.connection_mut(),
        &msg("测试", "学生丙", "text", "对，是改好了的"),
        false,
        1250.0,
        "2026-12-01T10:04:10+09:00",
    )
    .unwrap();
    assert_eq!(qid2_confirm, qid2);
    assert_eq!(
        store.get(&format!("marks_confirmed:{qid2}")).unwrap(),
        Some(json!(true))
    );
}
