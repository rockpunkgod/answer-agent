//! Open, align, parse and retain forwarded-message detail windows, separately from the main group cursor.
pub mod intake;
pub mod pages;
pub mod window;
use super::{
    chat::{Row, region::components},
    delivery::{Error, Result},
};
use image::RgbImage;
use regex::Regex;
use std::{collections::BTreeSet, sync::LazyLock};
fn err(s: &str) -> Error {
    Error::Navigation(s.into())
}
type Bounds = [i32; 4];
static WHEN: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"((?:\d{4}[-/])?\d{1,2}[-/]\d{1,2})?\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*$").unwrap()
});
fn lines(rows: &[Row]) -> Vec<(i32, i32, i32, String)> {
    let mut words = rows
        .iter()
        .filter(|r| r.2 >= 0.3 && !r.1.trim().is_empty())
        .collect::<Vec<_>>();
    words.sort_by_key(|r| r.0[1] + r.0[3]);
    let mut grouped: Vec<(f64, Vec<&Row>)> = vec![];
    for r in words {
        let mid = f64::from(r.0[1] + r.0[3]) / 2.;
        if grouped
            .last()
            .is_none_or(|v| (mid - v.0).abs() > 4.0f64.max(f64::from(r.0[3] - r.0[1]) * 0.45))
        {
            grouped.push((mid, vec![]));
        }
        grouped.last_mut().unwrap().1.push(r);
    }
    grouped
        .into_iter()
        .map(|(_, mut group)| {
            group.sort_by_key(|r| r.0[0]);
            (
                group.iter().map(|r| r.0[0]).min().unwrap(),
                group.iter().map(|r| r.0[1]).min().unwrap(),
                group.iter().map(|r| r.0[3]).max().unwrap(),
                group
                    .iter()
                    .map(|r| r.1.trim())
                    .collect::<Vec<_>>()
                    .join(" "),
            )
        })
        .collect()
}
pub fn body_top(rows: &[Row]) -> i32 {
    static DATE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[\d年月日./\s至—-]+$").unwrap());
    static PART: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\d{1,2}[-./月]\d{1,2}").unwrap());
    lines(rows)
        .into_iter()
        .take_while(|(_, y, _, t)| *y < 110 && !WHEN.is_match(t))
        .filter(|(_, _, _, t)| t.contains("聊天记录") || DATE.is_match(t) && PART.is_match(t))
        .map(|(_, _, end, _)| end)
        .max()
        .unwrap_or(54)
        + 5
}
fn luminance(p: [u8; 3]) -> u8 {
    ((19595 * u32::from(p[0]) + 38470 * u32::from(p[1]) + 7471 * u32::from(p[2]) + 32768) >> 16)
        as u8
}
pub fn photo_regions(
    im: &RgbImage,
    header: i32,
    at_end: bool,
) -> Result<(Vec<Bounds>, Vec<Bounds>)> {
    let (w, h) = (im.width() as i32, im.height() as i32);
    if w < 16 || header < 0 || header >= h {
        return Ok((vec![], vec![]));
    }
    let gray = im.pixels().map(|p| luminance(p.0)).collect::<Vec<_>>();
    let value = |x: i32, y: i32| gray[(y * w + x) as usize];
    let mask = (header..h)
        .flat_map(|y| (6..w - 9).map(move |x| u8::from(value(x, y) < 248)))
        .collect::<Vec<_>>();
    let mut photos = vec![];
    let mut fragments = vec![];
    for c in components(&mask, w - 15, h - header, 0, None)? {
        if c.w < 80 || c.h < 4 {
            continue;
        }
        let (x, y) = (c.x + 6, c.y + header);
        let ratio = |side: i32| {
            (0..3)
                .map(|n| {
                    (0..c.h)
                        .filter(|&i| value(x + side + n, y + i) < 248)
                        .count()
                })
                .max()
                .unwrap() as f64
                / c.h as f64
        };
        let left = ratio(0);
        let right = ratio(c.w - 3);
        if left.max(right) < 0.75 {
            continue;
        }
        let border = |dy: i32| {
            (0..3).any(|i| {
                if left.min(right) < 0.75 {
                    (2..c.w - 2).all(|k| value(x + k, y + dy + i) < 248)
                } else {
                    (0..c.w).filter(|&k| value(x + k, y + dy + i) < 248).count() as f64
                        > 0.85 * c.w as f64
                }
            })
        };
        let top = border(0);
        let mut bottom = border(c.h - 3);
        if top && y + c.h >= h - 2 {
            let mut edge = 0u64;
            let mut interior = 0u64;
            for k in 2..c.w - 2 {
                let v = value(x + k, y + c.h - 1);
                edge += u64::from(v.abs_diff(value(x + k, y)));
                for i in c.h - 4..c.h - 1 {
                    interior += u64::from(v.abs_diff(value(x + k, y + i)));
                }
            }
            let width = (c.w - 4) as u64;
            bottom = bottom && edge < 8 * width && interior > 3 * width;
            if at_end && !bottom {
                return Err(err("转发记录末图下边框不完整"));
            }
        }
        if at_end && top != bottom && (y < header + 20 || y + c.h >= h - 20) {
            return Err(err("转发记录图片起止边框不完整"));
        }
        let b = [x, y, x + c.w, y + c.h];
        if top != bottom && (y <= header + 2 || y + c.h >= h - 2) {
            fragments.push(b);
        } else if c.h >= 40 && top && bottom {
            photos.push(b);
        }
    }
    photos.sort_by_key(|b| (b[1], b[0]));
    Ok((photos, fragments))
}
pub fn crop(im: &RgbImage, [l, t, r, b]: Bounds) -> RgbImage {
    image::imageops::crop_imm(im, l as u32, t as u32, (r - l) as u32, (b - t) as u32).to_image()
}
#[derive(Clone)]
pub struct Entry {
    pub sender: String,
    pub when: String,
    pub text: String,
    pub crop: Option<RgbImage>,
    pub top: i32,
    pub bottom: i32,
}
enum Content {
    Photo(Bounds),
    Sender(String, String),
    Text(String, i32),
}
pub fn parse_record(
    im: &RgbImage,
    rows: &[Row],
    header: Option<i32>,
    at_end: bool,
) -> Result<Vec<Entry>> {
    let head = header.unwrap_or_else(|| body_top(rows));
    let (photos, fragments) = photo_regions(im, head, at_end)?;
    let outside = rows
        .iter()
        .filter(|r| {
            let (x, y) = (r.0[0] + r.0[2], r.0[1] + r.0[3]);
            y >= 2 * head
                && !photos
                    .iter()
                    .chain(&fragments)
                    .any(|b| 2 * b[0] <= x && x < 2 * b[2] && 2 * b[1] <= y && y < 2 * b[3])
        })
        .cloned()
        .collect::<Vec<_>>();
    let mut events = photos
        .into_iter()
        .map(|b| (b[1], b[0], Content::Photo(b)))
        .collect::<Vec<_>>();
    let mut names = BTreeSet::new();
    for (x, y, end, text) in lines(&outside) {
        if let Some(m) = WHEN.captures(&text) {
            let name = text[..m.get(0).unwrap().start()].trim();
            let separate = outside.iter().any(|r| {
                (r.0[1] - y).abs() <= 4
                    && r.0[0] > x + 40
                    && WHEN.find(r.1.trim()).is_some_and(|m| m.start() == 0)
            });
            if x <= 80
                && !name.is_empty()
                && (m.get(1).is_some() || name.contains('@') || names.contains(name) || separate)
            {
                names.insert(name.to_owned());
                let when = [m.get(1), m.get(2)]
                    .into_iter()
                    .flatten()
                    .map(|s| s.as_str())
                    .collect::<Vec<_>>()
                    .join(" ");
                events.push((
                    y,
                    x,
                    Content::Sender(
                        name.split('@').next().unwrap_or_default().trim().to_owned(),
                        when,
                    ),
                ));
                continue;
            }
        }
        events.push((y, x, Content::Text(text, end)));
    }
    events.sort_by_key(|a| (a.0, a.1));
    let mut entries: Vec<Entry> = vec![];
    let mut author = None;
    let mut new_message = true;
    for (y, _, event) in events {
        if let Content::Sender(s, t) = event {
            if at_end && author.is_some() && new_message {
                return Err(err("转发记录有发送行，但未能读取其内容"));
            }
            author = Some((s, t));
            new_message = true;
            continue;
        }
        let Some((s, t)) = &author else {
            if at_end && matches!(event, Content::Photo(_)) {
                return Err(err("转发记录图片缺少对应发送行"));
            }
            continue;
        };
        let (text, photo, end) = match event {
            Content::Photo([x, y, r, b]) => (
                String::new(),
                Some(crop(im, [x + 1, y + 1, r - 1, b - 1])),
                b,
            ),
            Content::Text(text, end) => {
                if !new_message {
                    if let Some(last) = entries.last_mut() {
                        if last.crop.is_none() {
                            last.text.push('\n');
                            last.text.push_str(&text);
                            last.bottom = end;
                            continue;
                        }
                    }
                }
                (text, None, end)
            }
            Content::Sender(..) => unreachable!(),
        };
        entries.push(Entry {
            sender: s.clone(),
            when: t.clone(),
            text,
            crop: photo,
            top: y,
            bottom: end,
        });
        new_message = false;
    }
    if at_end && author.is_some() && new_message {
        return Err(err("转发记录末条内容未读全"));
    }
    Ok(entries)
}
fn pending_photo(im: &RgbImage) -> bool {
    if im.width().max(im.height()) > 140 {
        return false;
    }
    let (mut sum, mut square) = (0f64, 0f64);
    for p in im.pixels() {
        let v = f64::from(luminance(p.0));
        sum += v;
        square += v * v;
    }
    let n = f64::from(im.width() * im.height());
    square / n - (sum / n) * (sum / n) < 144.
}
pub fn loading(entries: &[Entry]) -> bool {
    entries
        .iter()
        .any(|e| e.crop.as_ref().is_some_and(pending_photo))
}
