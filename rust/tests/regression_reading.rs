use answer_autopilot::{
    config::Settings,
    cursor::{
        controls::Rect,
        read_anchor::{minute, recall},
        receipts::{ChatPage, capture_boundary, same},
    },
    duty::{group_on, in_duty},
    intake_text::{bare_ack, question_numbers, settled_numbers},
    store::Store,
};
use chrono::{DateTime, Utc};
use serde_json::json;

fn utc(iso: &str) -> DateTime<Utc> {
    DateTime::parse_from_rfc3339(iso)
        .unwrap()
        .with_timezone(&Utc)
}

#[test]
fn fs_read_001_cross_midnight_and_weekend_duty_windows() {
    let dir = tempfile::tempdir().unwrap();
    let mut s = Settings::load(dir.path());
    s.values["duty_hours"] = json!("19:00-08:00");
    s.values["weekend_duty_start"] = json!("11:00");
    s.values["duty_timezone"] = json!("Asia/Tokyo");
    s.values["test_mode"] = json!(false);

    // Friday 18:59 JST -> outside duty; 19:00 JST -> inside duty.
    assert!(!in_duty(&s, utc("2026-11-27T18:59:00+09:00")));
    assert!(in_duty(&s, utc("2026-11-27T19:00:00+09:00")));
    // Saturday 07:59 JST belongs to Friday's overnight shift; 08:00 JST closes it.
    assert!(in_duty(&s, utc("2026-11-28T07:59:00+09:00")));
    assert!(!in_duty(&s, utc("2026-11-28T08:00:00+09:00")));
    // Saturday weekend shift starts early at 11:00 JST.
    assert!(!in_duty(&s, utc("2026-11-28T10:59:00+09:00")));
    assert!(in_duty(&s, utc("2026-11-28T11:00:00+09:00")));
    // Monday 07:30 JST still belongs to Sunday's shift; 11:30 JST is closed (weekday).
    assert!(in_duty(&s, utc("2026-11-30T07:30:00+09:00")));
    assert!(!in_duty(&s, utc("2026-11-30T11:30:00+09:00")));

    // Test mode forces 24/7 duty and isolates only the configured test group.
    s.values["test_mode"] = json!(true);
    s.values["test_group"] = json!("测试");
    assert!(in_duty(&s, utc("2026-11-30T11:30:00+09:00")));
    assert!(group_on(&s, &json!({"name": "测试", "enabled": 0})));
    assert!(!group_on(&s, &json!({"name": "正式答疑群A", "enabled": 1})));
}

#[test]
fn fs_read_002_cross_day_clock_anchors_and_recall_notices() {
    assert_eq!(
        minute("23:55", "2026-11-28T23:56:00+09:00"),
        Some((
            chrono::NaiveDate::from_ymd_opt(2026, 11, 28).unwrap(),
            23,
            55
        ))
    );
    assert_eq!(
        minute("昨天 23：50", "2026-11-29T00:05:00+09:00"),
        Some((
            chrono::NaiveDate::from_ymd_opt(2026, 11, 28).unwrap(),
            23,
            50
        ))
    );
    assert_eq!(
        minute("前天 08:10", "2026-11-29T09:00:00+09:00"),
        Some((
            chrono::NaiveDate::from_ymd_opt(2026, 11, 27).unwrap(),
            8,
            10
        ))
    );
    assert_eq!(
        minute("星期五 19:30", "2026-11-29T10:00:00+09:00"),
        Some((
            chrono::NaiveDate::from_ymd_opt(2026, 11, 27).unwrap(),
            19,
            30
        ))
    );
    assert_eq!(minute("25:00", "2026-11-29T10:00:00+09:00"), None);

    assert_eq!(recall("你撤回了一条消息"), Some((true, String::new())));
    assert_eq!(
        recall("来自微信的同学甲撤回了一条消息"),
        Some((false, "同学甲".to_owned()))
    );
    assert_eq!(recall("超过两分钟的消息无法撤回"), None);
}

#[test]
fn fs_read_003_boundary_rejects_bottom_cut_tall_bubble_and_matches_stable_tail() {
    let dir = tempfile::tempdir().unwrap();
    let store = Store::open(&dir.path().join("autopilot.db")).unwrap();
    let chat = Rect {
        left: 200,
        top: 60,
        right: 900,
        bottom: 700,
    };

    // Last bubble cut at the bottom (not top-only) must refuse capture so we never drift the cursor.
    let bottom_cut = ChatPage {
        chat,
        rows: vec![json!({
            "side": "left",
            "sender": "学生A",
            "kind": "text",
            "fingerprint": "这是一段很长的题干消息",
            "text": "这是一段很长的题干消息",
            "cut": true,
            "box": [220, 500, 860, 700]
        })],
    };
    let err = capture_boundary(store.connection(), "测试", &bottom_cut).unwrap_err();
    assert!(err.to_string().contains("底部未显示"));

    // Clean bubbles produce version-4 boundary tail capped at 4 non-center rows.
    let clean = ChatPage {
        chat,
        rows: vec![
            json!({"side":"center","text":"昨天 23:55"}),
            json!({"side":"left","sender":"学生A","kind":"text","fingerprint":"请看第12题为什么选B","text":"请看第12题为什么选B","cut":false,"box":[220,100,600,150]}),
            json!({"side":"left","sender":"学生A","kind":"image","fingerprint":"0000000000000000","text":"","cut":false,"box":[220,170,420,380]}),
        ],
    };
    let b = capture_boundary(store.connection(), "测试", &clean).unwrap();
    assert_eq!(b["version"], 4);
    assert_eq!(b["tail"].as_array().unwrap().len(), 2);
}

#[test]
fn fs_read_004_bubble_matching_tolerates_minor_ocr_jitter_but_rejects_distinct_history() {
    let m1 = json!({
        "side": "left",
        "sender": "学生甲",
        "kind": "text",
        "fingerprint": "老师请问第21题和第22题为什么不能选C选项呢我看原文提到了",
        "sender_cut": false
    });
    let m1_ocr_jitter = json!({
        "side": "left",
        "sender": "学生甲",
        "kind": "text",
        "fingerprint": "老师请问第21题和第22题为什么不能选C选项呢我看原文提到T",
        "sender_cut": false
    });
    let m_different_history = json!({
        "side": "left",
        "sender": "学生甲",
        "kind": "text",
        "fingerprint": "昨天那篇完形填空第41题我已经听懂了谢谢老师",
        "sender_cut": false
    });
    assert!(same(&m1, &m1_ocr_jitter));
    assert!(!same(&m1, &m_different_history));

    // Image hash tolerance (64-char binary fingerprint: Hamming <= 40 matches; 56+ diff does not).
    let img_a =
        json!({"side":"left","sender":"学生甲","kind":"image","fingerprint":"0".repeat(64)});
    let img_near = json!({"side":"left","sender":"学生甲","kind":"image","fingerprint":format!("{}{}", "0".repeat(56), "1".repeat(8))});
    let img_far =
        json!({"side":"left","sender":"学生甲","kind":"image","fingerprint":"1".repeat(64)});
    assert!(same(&img_a, &img_near));
    assert!(!same(&img_a, &img_far));
}

#[test]
fn fs_read_005_mixed_text_acknowledgements_and_question_range_parsing() {
    assert!(bare_ack("谢谢老师～"));
    assert!(bare_ack("＠晨晨老师 [表情] 好的明白啦"));
    assert!(!bare_ack("老师第3题为什么不选A？"));
    assert!(!bare_ack("还没懂第5题"));

    let nums = question_numbers("帮我看第12-15题、第三题，还有第28题；这篇是2026年3月5日做的共4篇")
        .unwrap();
    for expected in [3, 12, 13, 14, 15, 28] {
        assert!(nums.contains(&expected), "missing {expected} in {nums:?}");
    }
    // Years/dates/counts with units (4篇, 2026年, 3月, 5日) must not pollute question numbers.
    assert!(!nums.contains(&4));
    assert!(!nums.contains(&2026));
    assert!(!nums.contains(&5));

    let settled = settled_numbers("第12题明白了。第15题还是不懂为什么选B？").unwrap();
    assert!(settled.contains(&12));
    assert!(!settled.contains(&15));
}
