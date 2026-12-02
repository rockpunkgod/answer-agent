#![cfg(all(windows, feature = "native-ocr"))]

use answer_autopilot::cursor::{
    chat::parse_rows,
    controls::{Layout, Rect},
};
use image::{Rgb, RgbImage};

#[test]
fn short_photo_requires_a_cache_match_and_keeps_real_text() {
    let background = [245, 247, 250];
    let mut screen = RgbImage::from_pixel(520, 240, Rgb(background));
    for y in 45..102 {
        for x in 16..316 {
            let light = 132 + ((x + y) % 70) as u8;
            screen.put_pixel(x, y, Rgb([light, light - 3, light - 6]));
        }
    }
    for y in 125..167 {
        for x in 16..202 {
            screen.put_pixel(x, y, Rgb([228, 231, 235]));
        }
    }
    for y in 137..152 {
        for x in (30..177).step_by(3) {
            screen.put_pixel(x, y, Rgb([30, 30, 30]));
        }
    }
    let layout = Layout {
        chat: Rect {
            left: 0,
            top: 0,
            right: 520,
            bottom: 240,
        },
        background,
        header: Rect::default(),
        sidebar: Rect::default(),
        composer: Rect::default(),
    };
    let rows = [
        ([28, 58, 285, 68], "Printed paragraph".into(), 0.98),
        ([28, 83, 160, 93], "Sample page footer".into(), 0.98),
        ([28, 137, 176, 151], "请帮我看看这一题".into(), 0.98),
    ];
    let without = parse_rows(&screen, &layout, &rows, &mut |_| None, None, 0).unwrap();
    assert_eq!(
        without.messages.iter().map(|m| m.kind).collect::<Vec<_>>(),
        ["text", "text"]
    );
    let mut attempts = Vec::new();
    let mut photo = |tile: &RgbImage| {
        attempts.push(tile.dimensions());
        tile.dimensions() == (300, 57)
    };
    let with_cache =
        parse_rows(&screen, &layout, &rows, &mut |_| None, Some(&mut photo), 0).unwrap();
    assert!(attempts.contains(&(300, 57)));
    assert_eq!(
        with_cache
            .messages
            .iter()
            .map(|m| m.kind)
            .collect::<Vec<_>>(),
        ["image", "text"]
    );
    assert_eq!(with_cache.messages[1].text, "请帮我看看这一题");
}
