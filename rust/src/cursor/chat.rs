//! Parse a single immutable chat frame. Pixel coordinates in messages refer to the whole window.
mod bands;
pub fn dhash(image: &image::RgbImage, size: usize) -> String {
    bands::dhash(image, size)
}
mod glyphs;
pub(super) mod region;

use super::controls::{Layout, Rect};
use super::delivery::{Error, Result};
use super::pixels::Pixels;
use answer_vision::detector::PageOcr;
use image::RgbImage;
use regex::Regex;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::sync::LazyLock;

pub type Row = ([i32; 4], String, f64);
type Box4 = [i32; 4];
pub type PhotoCheck<'a> = dyn FnMut(&RgbImage) -> bool + 'a;

#[derive(Clone)]
pub struct ChatMessage {
    pub side: &'static str,
    pub sender: String,
    pub kind: &'static str,
    pub text: String,
    pub bounds: Box4,
    pub thumb: Option<RgbImage>,
    pub fingerprint: String,
    pub cut: bool,
    pub sender_cut: bool,
    pub extra: Value,
}
impl ChatMessage {
    pub fn record(&self) -> Value {
        json!({"side":self.side,"sender":self.sender,"kind":self.kind,"text":self.text,
            "box":self.bounds,"fingerprint":self.fingerprint,"cut":self.cut,"sender_cut":self.sender_cut,"extra":self.extra})
    }
}
pub struct ParsedChat {
    pub messages: Vec<ChatMessage>,
    pub jump: bool,
    pub unread_above: Option<u32>,
}

pub fn frame_crop(image: &Pixels, r: Rect) -> Result<RgbImage> {
    if r.left < 0
        || r.top < 0
        || r.right <= r.left
        || r.bottom <= r.top
        || r.right as usize > image.width
        || r.bottom as usize > image.height
        || image.rgb.len() != image.width * image.height * 3
    {
        return Err(Error::Navigation("聊天截图区域无法读取".into()));
    }
    let mut bytes = Vec::with_capacity(((r.right - r.left) * (r.bottom - r.top) * 3) as usize);
    for y in r.top..r.bottom {
        let start = (y as usize * image.width + r.left as usize) * 3;
        bytes.extend_from_slice(&image.rgb[start..start + ((r.right - r.left) * 3) as usize]);
    }
    RgbImage::from_raw((r.right - r.left) as u32, (r.bottom - r.top) as u32, bytes)
        .ok_or_else(|| Error::Navigation("聊天截图像素无法读取".into()))
}

pub fn parse_chat(
    frame: &Pixels,
    layout: &Layout,
    ocr: &mut PageOcr,
    photo: Option<&mut PhotoCheck<'_>>,
    previous_cursor: u8,
) -> Result<ParsedChat> {
    let crop = frame_crop(frame, layout.chat)?;
    let raw = ocr
        .rows(&crop, false, false)
        .map_err(|e| Error::Navigation(e.to_string()))?;
    parse_rows(
        &crop,
        layout,
        &raw,
        &mut |im| ocr.rows(im, true, false).ok(),
        photo,
        previous_cursor,
    )
}

static UNREAD: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^.{0,2}?(\d{1,4})\s*条新消息$").unwrap());
static JUMP: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^(回到最新位置|\d+\s*条新消息)$").unwrap());
static NOISE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"回到最新位置|\d+\s*条新消息|^\s*[)）>]+\s*$|^\s*[)）]*\s*\d{1,3}\s*["”″'’]\s*$"#)
        .unwrap()
});
fn top_pill(b: Box4, w: i32, h: i32) -> bool {
    f64::from(b[1]) < h as f64 * 0.15 && f64::from(b[0]) > w as f64 * 0.5
}
fn sub(im: &RgbImage, [l, t, r, b]: Box4) -> RgbImage {
    image::imageops::crop_imm(
        im,
        l as u32,
        t as u32,
        (r - l + 1) as u32,
        (b - t + 1) as u32,
    )
    .to_image()
}
fn contrast(p: [u8; 3], bg: [u8; 3]) -> u8 {
    (0..3).map(|i| p[i].abs_diff(bg[i])).max().unwrap()
}
fn mark(ink: &mut [u8], w: usize, boxes: &BTreeSet<Box4>) {
    for &[l, t, r, b] in boxes {
        for y in t..=b {
            ink[y as usize * w + l as usize..=y as usize * w + r as usize].fill(1);
        }
    }
}

pub fn parse_rows(
    crop: &RgbImage,
    layout: &Layout,
    raw: &[Row],
    name_ocr: &mut dyn FnMut(&RgbImage) -> Option<Vec<Row>>,
    mut photo: Option<&mut PhotoCheck<'_>>,
    previous_cursor: u8,
) -> Result<ParsedChat> {
    let (w, h) = (crop.width() as i32, crop.height() as i32);
    if w < 1 || h < 1 {
        return Err(Error::Navigation("聊天截图为空".into()));
    }
    let diff: Vec<_> = crop
        .pixels()
        .map(|p| contrast(p.0, layout.background))
        .collect();
    let mut ink: Vec<_> = diff
        .iter()
        .enumerate()
        .map(|(i, &d)| {
            let x = (i % w as usize) as i32;
            u8::from(d > 10 && x >= 14 && x < w - 14)
        })
        .collect();
    let (mut paper, other) = region::tiles(crop, &diff, &mut photo)?;
    let unread_above = raw
        .iter()
        .filter(|(b, _, _)| top_pill(*b, w, h))
        .find_map(|(_, s, _)| UNREAD.captures(s.trim()).and_then(|c| c[1].parse().ok()));
    let jump = raw
        .iter()
        .any(|(b, s, _)| !top_pill(*b, w, h) && JUMP.is_match(s.trim()));
    let rows: Vec<_> = raw
        .iter()
        .filter(|r| !NOISE.is_match(&r.1))
        .filter_map(|r| {
            let text = r.1.replace("转换完成", "");
            let text = text.trim();
            (!text.is_empty()).then(|| (r.0, text.to_string(), r.2))
        })
        .collect();
    let pill = region::pill(crop, &diff, raw)?;
    let mut previous = None;
    if previous_cursor == 1 && (!paper.is_empty() || !pill.is_empty()) {
        previous = Some(bands::read(
            crop,
            layout,
            &ink,
            &rows,
            &BTreeSet::new(),
            name_ocr,
        )?);
    }
    mark(&mut ink, w as usize, &paper);
    if !pill.is_empty() {
        if previous_cursor == 2 {
            previous = Some(bands::read(crop, layout, &ink, &rows, &paper, name_ocr)?);
        }
        for &i in &pill {
            ink[i] = 0;
        }
    }
    let mut messages = bands::read(crop, layout, &ink, &rows, &paper, name_ocr)?;
    let mut recovered = BTreeSet::new();
    for b in other {
        let inside = messages.iter().any(|m| {
            let [l, t, r, bt] = m.bounds;
            m.side == "left"
                && m.kind == "text"
                && m.extra.get("file").is_none()
                && 2 * (b[1] + layout.chat.top) <= t + bt
                && t + bt <= 2 * (b[3] + layout.chat.top)
                && 2 * (b[0] + layout.chat.left) <= l + r
                && l + r <= 2 * (b[2] + layout.chat.left)
        });
        if inside && photo.as_mut().is_some_and(|check| check(&sub(crop, b))) {
            recovered.insert(b);
        }
    }
    if !recovered.is_empty() {
        if previous_cursor != 0 && previous.is_none() {
            previous = Some(messages);
        }
        mark(&mut ink, w as usize, &recovered);
        for &i in &pill {
            ink[i] = 0;
        }
        paper.extend(recovered);
        messages = bands::read(crop, layout, &ink, &rows, &paper, name_ocr)?;
    }
    if let Some(old) = previous {
        for m in &mut messages {
            m.extra["previous_observations"] = Value::Array(
                old.iter()
                    .filter(|o| {
                        let cy = o.bounds[1] + o.bounds[3];
                        !o.cut && 2 * m.bounds[1] <= cy && cy <= 2 * m.bounds[3]
                    })
                    .map(ChatMessage::record)
                    .collect(),
            );
        }
    }
    Ok(ParsedChat {
        messages,
        jump,
        unread_above,
    })
}
