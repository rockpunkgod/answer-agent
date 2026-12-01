use answer_autopilot::segments::*;
use serde_json::json;

#[test]
fn preserve_essay_lines_and_annotate_first_message_only() {
    let blocks =
        writing_blocks("批改。\n【范文开始】Dear Amy,\nThanks.\nLi Hua【范文结束】\n建议。");
    assert_eq!(blocks[1], (true, "Dear Amy,\nThanks.\nLi Hua".to_owned()));
    assert_eq!(
        freeze_messages(&blocks, "＠学生 ", 80).unwrap(),
        ["＠学生 批改。", "Dear Amy,\nThanks.\nLi Hua", "建议。"]
    );
}

#[test]
fn frozen_objective_tasks_preserve_paragraphs_even_with_writing_blocks() {
    let blocks = [
        (false, "先看57空。\n\n再看61空。".to_owned()),
        (true, "Dear Amy,\nThanks.\nLi Hua".to_owned()),
        (false, "最后看题干。\r\n再核原文。".to_owned()),
    ];
    assert_eq!(
        freeze_messages(&blocks, "＠学生 ", 3500).unwrap(),
        [
            "＠学生 先看57空。",
            "再看61空。",
            "Dear Amy,\nThanks.\nLi Hua",
            "最后看题干。",
            "再核原文。"
        ]
    );
}

#[test]
fn legacy_paragraphs_and_frozen_messages_use_distinct_limits() {
    assert_eq!(
        segments("😀一二三四。后一段！）结束。", 4),
        ["😀一二三四。", "后一段！）结束。"]
    );
    assert_eq!(
        freeze_messages(&[(false, "😀一二三四。".into())], "", 4).unwrap(),
        ["😀一二三", "四。"]
    );
    let row = json!({"answer":"已编辑的题。", "answer_messages":"[\"已冻结的消息。\"]"});
    assert_eq!(answer_messages(&row, 1).unwrap(), json!(["已冻结的消息。"]));
    assert!(freeze_messages(&[], "", 0).is_err());
}

#[test]
fn summary_markers_and_verified_retake_scope_are_preserved() {
    assert_eq!(
        split_summary("正文。\n第12题B，第15题选D。"),
        ("正文。", "第12题B，第15题选D。")
    );
    assert_eq!(
        split_summary("正文【汇总】嵌入【汇总】最后"),
        ("正文【汇总】嵌入", "最后")
    );
    assert_eq!(
        split_unclear("前\n【看不清】9，9\n【看不清】9、٣\n后"),
        (
            "前\n\n\n后".to_owned(),
            vec!["9".to_owned(), "9".into(), "٣".into()]
        )
    );
    assert_eq!(
        without_retake_requests("先看态度，麻烦再拍一张，选项一起带上。下一句。"),
        "先看态度。下一句。"
    );
    assert_eq!(
        without_retake_requests("【范文开始】再拍一张。【范文结束】"),
        "【范文开始】再拍一张。【范文结束】"
    );
}

#[test]
fn human_sentence_fallback_preserves_original_english_and_numbers() {
    let text = "图片4的OCR里有cat和12。后面没问题。";
    assert_eq!(
        humanize(text, None),
        "第4张图的OCR里有cat和12。后面没问题。"
    );
    assert_eq!(
        humanize(text, Some(&mut |_| Some("第4张图有cat和12。".into()))),
        "第4张图有cat和12。后面没问题。"
    );
    assert_eq!(
        humanize(text, Some(&mut |_| Some("第4张图有cat。".into()))),
        humanize(text, None)
    );
}
