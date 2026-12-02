use answer_autopilot::{
    answer_flow::{
        evidence::{READINGS, VERIFIED, missing_targets, same_stem, supporting_quote},
        grammar_review::conflicts,
        keys::{answer_fits, answer_same, for_task, parse_key},
    },
    segments::{split_unclear, without_retake_requests},
};
use serde_json::json;

#[test]
fn fs_vision_001_embedded_verified_papers_and_reading_transcripts_integrity() {
    assert!(
        VERIFIED["sections"].is_object() && !VERIFIED["sections"].as_object().unwrap().is_empty(),
        "verified_papers.json must contain non-empty sections"
    );
    assert!(
        READINGS.is_array() && !READINGS.as_array().unwrap().is_empty(),
        "reading_transcripts.json must contain non-empty transcript entries"
    );

    // Mixed-page evidence binding must isolate distinct passages on the same photo.
    let evidence = json!({
        "mixed_page": true,
        "paper_kind": "阅读理解",
        "passage": "Solar powered desalination stations reduced coastal freshwater shortages across Mediterranean islands."
    });
    let matching_task = json!({
        "type": "阅读理解",
        "material": "阅读A（Solar powered desalination stations）",
        "images": [1]
    });
    let other_task = json!({
        "type": "阅读理解",
        "material": "阅读B（Alpine glacier retreat monitoring）",
        "images": [1]
    });
    assert!(for_task(&evidence, &matching_task, true));
    assert!(!for_task(&evidence, &other_task, true));
}

#[test]
fn fs_vision_002_unclear_markers_and_essay_retake_protection() {
    let raw = "第1题选A。\n【看不清】第2空、3空\n第4题选C。\n【看不清】5";
    let (clean, unclear) = split_unclear(raw);
    assert_eq!(unclear, vec!["2", "3", "5"]);
    assert!(!clean.contains("【看不清】"));

    // Retake phrases in ordinary commentary are stripped when verified readable,
    // but text inside 【范文开始】…【范文结束】 must NEVER be altered.
    let mixed = "分析完毕，麻烦再拍一张清晰版，选项一起带上。\n【范文开始】Please take another photo of the notice. 麻烦再拍一张。【范文结束】";
    let stripped = without_retake_requests(mixed);
    assert!(stripped.contains(
        "【范文开始】Please take another photo of the notice. 麻烦再拍一张。【范文结束】"
    ));
    assert!(!stripped.starts_with("分析完毕，麻烦再拍一张"));
}

#[test]
fn fs_vision_003_stem_matching_and_verbatim_quote_verification() {
    assert!(same_stem(
        "What does the author imply in paragraph 3?",
        "What does the author imply in paragraph 3 ?"
    ));
    assert!(!same_stem(
        "What does the author imply in paragraph 3?",
        "Why did the researcher cancel the field trip?"
    ));

    let item = json!({
        "passage": "During the 2024 survey, volunteers recorded sixty migrating birds near the coastal wetland every morning."
    });
    let matched = supporting_quote(&item, "volunteers recorded sixty migrating birds");
    assert_eq!(matched, "volunteers recorded sixty migrating birds");

    // Fabricated quote not present in the printed passage must be rejected.
    let fabricated = supporting_quote(&item, "volunteers built a permanent research tower");
    assert!(fabricated.is_empty());
}

#[test]
fn fs_vision_004_reference_key_parsing_and_grammar_alternatives() {
    let key = parse_key("21-25: ABDCA\n26. taking / to take; 27. was built");
    assert_eq!(key["21"], "A");
    assert_eq!(key["25"], "A");
    assert_eq!(key["26"], "taking / to take");
    assert_eq!(key["27"], "was built");

    assert!(answer_same("【答案】B", "b"));
    assert!(answer_fits("which", "which/that", true));
    assert!(answer_fits("that", "which 或 that", true));
    assert!(!answer_fits("what", "which/that", true));

    // Missing targets detects requested blanks omitted from draft summary.
    let missing = missing_targets("第21-23题", "21 A，23 C");
    assert_eq!(missing.len(), 1);
    assert!(missing.iter().any(|m| m == "22"));
}

#[test]
fn fs_vision_006_verified_grammar_blank_detects_adjacent_sentence_as_wrong_evidence() {
    let mut bounds = json!({"18":{
        "before":"Guests arrived at the station,",
        "after":"volunteers handed out maps beside the entrance.",
        "verified":true
    }});
    let wrong = "第18空先看结构，空后面 the guide announced 也有主语和谓语。";
    let right = "第18空的空后面是 volunteers handed out maps，结合下一句看过去发生的动作。";
    let comparison = "第18空的空后面是 volunteers handed out maps。有人说空后面 the guide announced 的说法不对，那是下一句。";
    let unchecked = Default::default();
    let issue = conflicts(wrong, "18 and", &bounds, &unchecked).unwrap();
    assert!(
        issue["18"]
            .as_str()
            .is_some_and(|text| text.contains("volunteers handed"))
    );
    assert_eq!(
        conflicts(right, "18 and", &bounds, &unchecked).unwrap(),
        json!({})
    );
    assert_eq!(
        conflicts(comparison, "18 and", &bounds, &unchecked).unwrap(),
        json!({})
    );
    bounds["18"]["verified"] = false.into();
    assert_eq!(
        conflicts(wrong, "18 and", &bounds, &unchecked).unwrap(),
        json!({})
    );
}

#[cfg(all(windows, feature = "native-ocr"))]
#[test]
fn fs_vision_005_local_paper_bank_fts_lookup_and_reliability_ranking() {
    use answer_autopilot::worker::search_native::bank;
    use std::path::Path;

    let dir = tempfile::tempdir().unwrap();
    let verified =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../helpdesk/autopilot/verified_papers.json");
    let mut db = bank::open(dir.path(), &verified).unwrap();

    // Store a synthetic ZYB paper with an explicit answer key and photo hash.
    let candidate = json!({
        "text": "Synthetic Passage: Coastal engineers restored salt marshes across three estuaries to protect nesting cranes from autumn storms. 31. What helped protect the cranes? A. Restoring salt marshes B. Building seawalls",
        "passage": "Coastal engineers restored salt marshes across three estuaries to protect nesting cranes from autumn storms.",
        "questions": [{"number":"31","stem":"What helped protect the cranes?","options":{"A":"Restoring salt marshes","B":"Building seawalls"}}]
    });
    let photo_hash = "synthetic_photo_sha256_0001";
    let paper_id = bank::remember(
        &mut db,
        &candidate,
        "31. A",
        "Restoring salt marshes protected nesting cranes.",
        photo_hash,
        "synthetic_test",
    )
    .unwrap();
    assert!(paper_id > 0);

    // Lookup by photo hash and FTS keywords recovers exact photo match & original_key standing.
    let found = bank::find(
        &db,
        "Coastal engineers restored salt marshes across three estuaries to protect nesting cranes",
        photo_hash,
        None,
        false,
    )
    .unwrap();
    assert!(
        found["matches"]
            .as_array()
            .unwrap()
            .iter()
            .any(|m| m["exact_photo"] == true),
        "expected exact_photo match in {found}"
    );
    let hint = format!("bank:{paper_id}");
    assert_eq!(found["keys"][&hint], "31.A");
    assert_eq!(found["levels"][&hint], json!(["original_key"]));
}
