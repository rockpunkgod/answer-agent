use answer_autopilot::{
    answer_flow::{Models, Review, verdict},
    config::Settings,
    segments::summary_items,
    service::question_review::check_summary,
    store::Store,
};
use serde_json::{Value, json};
use std::collections::VecDeque;

#[cfg(feature = "native-ocr")]
#[test]
fn reading_review_binds_the_printed_passage_and_corrects_adjacent_margin_ink() {
    use answer_autopilot::answer_flow::evidence::{READINGS, VERIFIED};
    use answer_vision::checked_papers::reviewed_ink;
    let sheets = READINGS.as_array().unwrap();
    let dat = sheets
        .iter()
        .find(|s| s["questions"]["30"]["stem"] == "What is an advantage of the DAT?")
        .unwrap();
    let restaurant = sheets
        .iter()
        .find(|s| s["questions"]["21"]["options"]["D"] == "They charge for daily deliveries.")
        .unwrap();
    let gill = sheets
        .iter()
        .find(|s| s["questions"]["24"]["options"]["D"] == "Cooperating with the locals.")
        .unwrap();
    assert_eq!(restaurant["photos"][1], gill["photos"][0]);
    assert_eq!(gill["photos"][1], dat["photos"][0]);
    for (sheet, n) in [(restaurant, "21"), (gill, "24"), (dat, "30")] {
        assert_eq!(sheet["requires_question_scope"], true);
        assert_eq!(
            sheets
                .iter()
                .filter(|s| s["photos"] == sheet["photos"] && s["questions"].get(n).is_some())
                .count(),
            1
        );
    }
    for (photo, n, wrong, right) in [
        (&gill["photos"][0], "24", "A", "D"),
        (&dat["photos"][1], "31", "B", "C"),
    ] {
        let observed = json!({"status":"GRADED","materials":[{"type":"阅读理解","material":"暂未绑定","items":[
            {"number":n,"student":wrong,"mark":"错","correction":"margin note"}]}]});
        let reviewed = reviewed_ink(&VERIFIED, photo.as_str().unwrap(), &observed);
        let rows: Vec<_> = reviewed["materials"]
            .as_array()
            .unwrap()
            .iter()
            .flat_map(|m| m["items"].as_array().unwrap())
            .filter(|row| row["number"] == n)
            .collect();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["student"], right);
        assert_eq!(rows[0]["mark"], "对");
        assert_eq!(rows[0]["correction"], "");
    }
}

#[test]
fn quoted_reading_restores_only_an_independently_supported_missing_conclusion() {
    use answer_autopilot::answer_flow::followup::finish_reading_choice;
    let task = json!({
        "type":"阅读理解","targets":"18","quoted_reading":12,"_independent_reading":{"18":"B"},
        "_semantic_items":{"18":{"options":{"A":"It guarantees accuracy.","B":"It may reduce errors."},
            "passage":"The method might reduce the number of errors."}}
    });
    let body = "第18题看原文 might reduce the number of errors，表示能减少出错的可能性。";
    let repaired = finish_reading_choice(&task, body, "18 B");
    assert!(repaired.starts_with(body));
    assert!(repaired.ends_with("所以第18题选 B，It may reduce errors。"));
    assert!(check_summary(&repaired, "18 B", false).starts_with("讲解与汇总相符"));
    for (draft, summary) in [
        (body, "18 A"),
        (body, "18 B；19 C"),
        ("同学，我来分析一下。", "18 B"),
        ("原句 might reduce the number of errors，所以选 A。", "18 B"),
        (
            "原句 might reduce the number of errors，但我还不能确定。",
            "18 B",
        ),
        (repaired.as_str(), "18 B"),
    ] {
        assert_eq!(finish_reading_choice(&task, draft, summary), draft);
    }
    let mut article = task.clone();
    article["_independent_reading"]["18"] = json!("A");
    article["_semantic_items"]["18"]["options"]["A"] = json!("It resulted in fewer errors.");
    article["_semantic_items"]["18"]["passage"] =
        json!("A study of the new method found fewer errors.");
    let quoted = "这题的依据是 A study of the new method found fewer errors，研究发现出错减少了。";
    assert!(finish_reading_choice(&article, quoted, "18 A").contains("所以第18题选 A"));
    let rejected = format!("{quoted}但 A 不成立。");
    assert_eq!(finish_reading_choice(&article, &rejected, "18 A"), rejected);
}

#[test]
fn reading_review_revises_only_the_scoped_factual_assertion() {
    use answer_autopilot::answer_flow::{evidence::READINGS, repairs::repair_reviewed_claims};
    let sheets = READINGS.as_array().unwrap();
    let dat = sheets
        .iter()
        .find(|s| s["questions"]["30"]["stem"] == "What is an advantage of the DAT?")
        .unwrap();
    let restaurants = sheets
        .iter()
        .find(|s| s["questions"]["21"]["options"]["D"] == "They charge for daily deliveries.")
        .unwrap();
    let wanted = |nums: &[&str]| nums.iter().map(|n| n.to_string()).collect();
    let full = wanted(&["28", "29", "30", "31"]);
    let comparison = "A篇是信息块检索，D篇靠的是连贯的叙事线索，C篇要核题干。";
    // Register a synthetic opening so the real conversation stays outside the test fixture.
    use sha2::{Digest, Sha256};
    let mut scoped = dat.clone();
    let opening = format!("第30题问DAT测验。{comparison}");
    scoped["overview_claim_edits"][0]["opening_sha256"] =
        json!(format!("{:x}", Sha256::digest(opening.as_bytes())));
    let fixed = repair_reviewed_claims(&opening, &full, &scoped);
    assert!(fixed.contains("D篇开头用一位用户的经历举例，后文转向AI助手的用途"));
    for other in [
        format!("上周那份卷的{comparison}"),
        format!("下面回顾上周那份卷。{comparison}"),
        format!("先看上周那份卷。{opening}"),
        format!("第30题问DAT测验。上周那份卷的{comparison}"),
    ] {
        assert_eq!(repair_reviewed_claims(&other, &full, &scoped), other);
        assert_eq!(repair_reviewed_claims(&other, &full, dat), other);
    }
    assert_eq!(
        repair_reviewed_claims(&opening, &wanted(&["30"]), &scoped),
        opening
    );
    for allowed in [
        "A篇是信息块检索，D篇开头叙述了一位使用者的经历，C篇引述研究者的话。",
        "如果有人说A篇是信息块检索，D篇是叙事线索连贯，C篇要怎么判断？",
    ] {
        assert_eq!(repair_reviewed_claims(allowed, &full, dat), allowed);
    }
    let first = "第21题先对照两家。D 选项 They charge for daily deliveries 只符合 Xin Rong Ji，Ensue 没提。\n接着做第22题。";
    let repaired = repair_reviewed_claims(first, &wanted(&["21", "22"]), restaurants);
    assert!(repaired.contains("没有说向客人收配送费"));
    assert!(repaired.ends_with("\n接着做第22题。"));
    assert_eq!(
        repair_reviewed_claims(&repaired, &wanted(&["21", "22"]), restaurants),
        repaired
    );
    assert_eq!(
        repair_reviewed_claims(first, &wanted(&["22"]), restaurants),
        first
    );
    let wrong = "人工评分一定会带来偏差；which 指前面的人工评分。";
    let corrected = repair_reviewed_claims(wrong, &wanted(&["30"]), dat);
    assert!(corrected.contains("可能引入偏差；which 指前面的人工评分"));
    for (open, close) in [
        ("『", "』"),
        ("‘", "’"),
        ("「", "」"),
        ("“", "”"),
        ("\"", "\""),
    ] {
        let quote = format!(
            "学生原话是{open}我先想了一下。人工评分一定会带来偏差。{close}我来解释这句话。"
        );
        assert_eq!(repair_reviewed_claims(&quote, &wanted(&["30"]), dat), quote);
        let attributed = format!("第30题，学生原话是{open}我看到第31题。{wrong}{close}我来解释。");
        assert_eq!(
            repair_reviewed_claims(&format!("{attributed}{wrong}"), &full, dat),
            format!("{attributed}{corrected}")
        );
    }
    let nested = format!(
        "第30题。学生原话是『里面写着‘it’s possible’。第31题。{wrong}』回到第31题。{wrong}"
    );
    assert_eq!(repair_reviewed_claims(&nested, &full, dat), nested);
    for text in [
        "人工评分一定会带来偏差吗？",
        "你刚才问，人工评分一定会带来偏差。",
        "原话是“看这里。人工评分一定会带来偏差。”",
        "第31题。人工评分一定会带来偏差。",
    ] {
        assert_eq!(repair_reviewed_claims(text, &wanted(&["30"]), dat), text);
    }
    assert_eq!(
        repair_reviewed_claims(wrong, &wanted(&["30"]), restaurants),
        wrong
    );
}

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
