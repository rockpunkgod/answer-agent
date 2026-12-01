use answer_autopilot::{
    answer_flow::{Models, Review, verdict},
    config::Settings,
    segments::summary_items,
    service::question_review::check_summary,
    store::Store,
};
use serde_json::{Value, json};
use std::collections::VecDeque;

struct MockModels {
    verdicts: VecDeque<Result<Value, String>>,
    answers: VecDeque<Result<String, String>>,
    verdict_calls: usize,
    answer_calls: usize,
}

impl MockModels {
    fn new(verdicts: Vec<Result<Value, String>>, answers: Vec<Result<String, String>>) -> Self {
        Self {
            verdicts: verdicts.into(),
            answers: answers.into(),
            verdict_calls: 0,
            answer_calls: 0,
        }
    }
}

impl Models for MockModels {
    fn answer(&mut self, _: &Value, _: &mut Value, _: usize, _: usize) -> Result<String, String> {
        self.answer_calls += 1;
        self.answers
            .pop_front()
            .unwrap_or_else(|| Err("no mock answer".into()))
    }
    fn verdict(
        &mut self,
        _: &Value,
        _: &Value,
        _: &Value,
        _: &Value,
        _: &str,
        _: &str,
    ) -> Result<Value, String> {
        self.verdict_calls += 1;
        self.verdicts
            .pop_front()
            .unwrap_or_else(|| Err("no mock verdict".into()))
    }
    fn classify(&mut self, _: &Value) -> Result<Value, String> {
        Ok(json!({}))
    }
    fn resend_request(&mut self, _: &str, _: &str, fixed: &str) -> Result<String, String> {
        Ok(fixed.to_owned())
    }
    fn human_sentence(&mut self, sentence: &str) -> Result<String, String> {
        Ok(sentence.to_owned())
    }
}

#[test]
fn fs_verify_001_summary_body_mismatch_and_pending_blank_detection() {
    // Summary agrees with body -> check_summary confirms agreement.
    let ok = check_summary(
        "第21题根据第一段选 B。第22题结合转折选 D。",
        "21 B，22 D",
        false,
    );
    assert!(ok.contains("相符"), "expected agreement note, got: {ok}");

    // Summary disagrees with body conclusion -> check_summary flags conflict.
    let bad = check_summary(
        "第21题根据第一段应该选 A。第22题选 D。",
        "21 B，22 D",
        false,
    );
    assert!(
        !bad.contains("相符") && !bad.is_empty(),
        "expected mismatch note, got: {bad}"
    );

    // Scoped grammar/objective items preserve Pending (待定) without dropping blanks.
    let items = summary_items("巩固 1. A 2. 待定 3. taking/to take", true, false, true).unwrap();
    assert_eq!(items.len(), 3);
    assert_eq!(items[0].0, "巩固1");
    assert_eq!(items[1].2, "待定");
    assert_eq!(items[2].2, "taking/to take");
}

#[test]
fn fs_verify_002_verdict_majority_settles_in_two_votes_and_rewrites_answer() {
    let dir = tempfile::tempdir().unwrap();
    let store = Store::open(&dir.path().join("autopilot.db")).unwrap();
    let cfg = Settings::load(dir.path());
    let row = json!({"id": 101, "group_name": "测试"});
    let ctx = Review {
        cfg: &cfg,
        db: store.connection(),
        row: &row,
        index: 1,
        total: 1,
    };

    let q = json!({
        "image_catalog": [{"id": 10, "image_number": 1}],
        "grading": {
            "images": [{
                "message_id": 10,
                "materials": [{
                    "type": "阅读理解",
                    "items": [{"number": 21, "mark": "错", "correction": "C"}]
                }]
            }]
        },
        "answer_keys": []
    });
    let mut task = json!({"type": "阅读理解", "targets": "21", "images": [1]});
    // Two agreeing ballots settle early without burning a 3rd verdict call.
    let mut models = MockModels::new(
        vec![
            Ok(json!({"21": ["C", "原文直接对应C"]})),
            Ok(json!({"21": ["C", "同上"]})),
            Ok(json!({"21": ["A", "不应调用第三票"]})),
        ],
        vec![Ok("第21题根据原文应选 C。\n【汇总】21 C".into())],
    );

    let revised = verdict::check(
        &ctx,
        &mut models,
        &q,
        &mut task,
        "第21题选 A。",
        "21 A",
        &json!({}),
    )
    .unwrap();
    assert_eq!(
        models.verdict_calls, 2,
        "2 agreeing votes must short-circuit 3rd vote"
    );
    assert_eq!(models.answer_calls, 1);
    assert!(revised.unwrap().contains("【汇总】21 C"));
}

#[test]
fn fs_verify_003_split_verdict_and_failed_rewrite_preserve_original_with_warn() {
    let dir = tempfile::tempdir().unwrap();
    let store = Store::open(&dir.path().join("autopilot.db")).unwrap();
    let cfg = Settings::load(dir.path());
    let row = json!({"id": 102, "group_name": "测试"});
    let ctx = Review {
        cfg: &cfg,
        db: store.connection(),
        row: &row,
        index: 1,
        total: 1,
    };

    let q = json!({
        "image_catalog": [{"id": 11, "image_number": 1}],
        "grading": {
            "images": [{
                "message_id": 11,
                "materials": [{
                    "type": "阅读理解",
                    "items": [{"number": 22, "mark": "错", "correction": "B"}]
                }]
            }]
        },
        "answer_keys": []
    });
    let mut task = json!({"type": "阅读理解", "targets": "22", "images": [1]});

    // 3-way split (A / B / D) must NOT rewrite and must record WARN event.
    let mut split_models = MockModels::new(
        vec![
            Ok(json!({"22": ["A", "票1"]})),
            Ok(json!({"22": ["B", "票2"]})),
            Ok(json!({"22": ["D", "票3"]})),
        ],
        vec![],
    );
    let out = verdict::check(
        &ctx,
        &mut split_models,
        &q,
        &mut task,
        "第22题选 A。",
        "22 A",
        &json!({}),
    )
    .unwrap();
    assert!(out.is_none());
    assert_eq!(split_models.verdict_calls, 3);
    assert_eq!(split_models.answer_calls, 0);

    // Majority rules B, but model ignores fixed_answers twice -> preserves original & sets _verdict_issue.
    let mut stubborn = MockModels::new(
        vec![
            Ok(json!({"22": ["B", "依据1"]})),
            Ok(json!({"22": ["B", "依据2"]})),
        ],
        vec![
            Ok("第22题还是选 A。\n【汇总】22 A".into()),
            Ok("第22题依然选 A。\n【汇总】22 A".into()),
        ],
    );
    let out2 = verdict::check(
        &ctx,
        &mut stubborn,
        &q,
        &mut task,
        "第22题选 A。",
        "22 A",
        &json!({}),
    )
    .unwrap();
    assert!(out2.is_none());
    assert_eq!(stubborn.answer_calls, 2);
    assert!(
        task["_verdict_issue"]
            .as_str()
            .unwrap_or("")
            .contains("重写未落实复核判定")
    );
}

#[test]
fn fs_verify_004_seven_five_duplicate_option_guard_blocks_invalid_rewrite() {
    let dir = tempfile::tempdir().unwrap();
    let store = Store::open(&dir.path().join("autopilot.db")).unwrap();
    let cfg = Settings::load(dir.path());
    let row = json!({"id": 103, "group_name": "测试"});
    let ctx = Review {
        cfg: &cfg,
        db: store.connection(),
        row: &row,
        index: 1,
        total: 1,
    };

    let q = json!({"image_catalog": [], "grading": {}, "answer_keys": []});
    let mut task = json!({"type": "七选五", "targets": "36-37", "images": []});
    let disputes =
        json!({"37": {"letter": "A", "quote": "Sentence A", "reason": "semantic match"}});

    // Semantic verdict wants blank 37 -> A, which collides with blank 36 = A.
    let mut models = MockModels::new(vec![Ok(json!({"37": ["A", "语义一致"]}))], vec![]);
    let out = verdict::check(
        &ctx,
        &mut models,
        &q,
        &mut task,
        "第36题选 A，第37题选 B。",
        "36 A，37 B",
        &disputes,
    )
    .unwrap();
    assert!(out.is_none());
    assert_eq!(models.answer_calls, 0);
    assert!(
        task["_verdict_issue"]
            .as_str()
            .unwrap_or("")
            .contains("同一选项填入两个空")
    );
}
