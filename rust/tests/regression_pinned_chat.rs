#![cfg(all(windows, feature = "native-ocr"))]

use answer_autopilot::cursor::{
    chat::{Row, parse_rows},
    controls::{Layout, Rect},
};
use image::{Rgb, RgbImage};

#[test]
fn fs_read_007_pinned_notice_is_not_a_chat_bubble() {
    let background = [245, 247, 250];
    let layout = Layout {
        chat: Rect {
            left: 35,
            top: 105,
            right: 335,
            bottom: 305,
        },
        header: Rect::default(),
        sidebar: Rect::default(),
        composer: Rect::default(),
        background,
    };
    let mut frame = RgbImage::from_pixel(300, 200, Rgb(background));
    for y in 6..60 {
        for x in 1..299 {
            frame.put_pixel(x, y, Rgb([220, 235, 253]));
        }
    }
    // A real left-side message starts immediately below the fixed header.
    for y in 60..102 {
        for x in 18..150 {
            frame.put_pixel(x, y, Rgb([226, 226, 226]));
        }
    }
    let notice = ([23, 13, 98, 28], "管理员置顶了".to_string(), 0.98);
    let question = ([25, 72, 138, 88], "请讲第十二题".to_string(), 0.98);
    let read = |frame: &RgbImage, rows: &[Row]| {
        parse_rows(frame, &layout, rows, &mut |_| None, None, 0).unwrap()
    };
    let parsed = read(&frame, &[notice.clone(), question.clone()]);
    assert_eq!(parsed.chat.top, layout.chat.top + 60);
    assert_eq!(parsed.chat.bottom, layout.chat.bottom);
    let messages = parsed.messages;
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].text, question.1);
    assert_eq!(messages[0].bounds[1], layout.chat.top + 60);
    assert!(messages[0].cut);

    // The same words in an ordinary chat bubble remain visible.
    let mut normal = RgbImage::from_pixel(300, 200, Rgb(background));
    for y in 6..45 {
        for x in 18..150 {
            normal.put_pixel(x, y, Rgb([226, 226, 226]));
        }
    }
    let parsed = read(&normal, std::slice::from_ref(&notice));
    assert_eq!(parsed.chat, layout.chat);
    assert!(parsed.messages.iter().any(|m| m.text == notice.1));
}

#[test]
fn v4_cache_matched_strip_preserves_only_its_former_text_boundary() {
    use answer_autopilot::cursor::{read_anchor, state::PARSER_VERSION};
    use serde_json::json;

    assert_eq!(PARSER_VERSION, 5);
    let background = [245, 247, 250];
    let layout = Layout {
        chat: Rect {
            left: 40,
            top: 105,
            right: 440,
            bottom: 370,
        },
        header: Rect::default(),
        sidebar: Rect::default(),
        composer: Rect::default(),
        background,
    };
    let mut frame = RgbImage::from_pixel(400, 265, Rgb(background));
    for y in 40..88 {
        for x in 20..280 {
            frame.put_pixel(x, y, Rgb([218, 218, 218]));
        }
    }
    for x in 36..84 {
        frame.put_pixel(x, 58, Rgb([30, 30, 30]));
    }
    for y in 168..204 {
        for x in 20..150 {
            frame.put_pixel(x, y, Rgb([222, 222, 222]));
        }
    }
    let rows = [
        (
            [25, 49, 232, 70],
            "An example of a passage in the strip".into(),
            0.99,
        ),
        ([28, 174, 138, 190], "请讲这篇阅读的新题".into(), 0.99),
    ];
    let read = |previous, hit| {
        parse_rows(
            &frame,
            &layout,
            &rows,
            &mut |_| None,
            Some(&mut |im| hit && im.width() == 260 && im.height() == 48),
            previous,
        )
        .unwrap()
        .messages
        .iter()
        .map(|m| m.record())
        .collect::<Vec<_>>()
    };
    let old = read(0, false);
    let new = read(4, true);
    assert_eq!(old.len(), 2);
    assert_eq!(new.len(), 2);
    assert_eq!(old[0]["kind"], "text");
    assert_eq!(new[0]["kind"], "image");
    assert_eq!(new[0]["extra"]["previous_observations"], json!([old[0]]));
    assert!(new[1]["extra"].get("previous_observations").is_none());
    assert!(
        read(0, true)[0]["extra"]
            .get("previous_observations")
            .is_none()
    );
    let anchor = |view: &[serde_json::Value], tail: &serde_json::Value| {
        read_anchor::anchor(
            view,
            std::slice::from_ref(tail),
            "2026-12-02T20:00:00+09:00",
            "",
            true,
            false,
            &mut Default::default(),
        )
    };
    assert_eq!(anchor(&new[..1], &old[0]), Some(0));
    assert_eq!(anchor(&new, &old[0]), Some(0));
    assert_eq!(anchor(&new[..1], &old[1]), None);
    assert_eq!(anchor(&[new[0].clone(), old[0].clone()], &old[0]), Some(0));
    let mut alternate = old[0].clone();
    alternate["text"] = json!("independent OCR orientation result");
    alternate["fingerprint"] = json!("independentocrorientationresult");
    let mut strip = new[0].clone();
    strip["extra"]["previous_upright_observations"] = json!([alternate]);
    assert_eq!(anchor(std::slice::from_ref(&strip), &alternate), Some(0));
    assert_eq!(
        read_anchor::anchor(
            &[strip],
            &[alternate, old[0].clone()],
            "2026-12-02T20:00:00+09:00",
            "",
            false,
            true,
            &mut Default::default()
        ),
        None
    );
}
