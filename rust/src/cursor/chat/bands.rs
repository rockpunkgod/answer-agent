use super::{Box4, ChatMessage, Layout, Result, Row, glyphs, region, sub};
use crate::cursor::fingerprint::{norm_name, text_key};
use answer_vision::photos::resize_pixels;
use image::{Rgb, RgbImage};
use serde_json::json;
use std::collections::BTreeSet;

pub(super) fn dhash(im: &RgbImage, size: usize) -> String {
    let gray: Vec<_> = im
        .pixels()
        .map(|p| {
            ((19595 * u32::from(p[0]) + 38470 * u32::from(p[1]) + 7471 * u32::from(p[2]) + 32768)
                >> 16) as u8
        })
        .collect();
    resize_pixels(
        &gray,
        im.width() as usize,
        im.height() as usize,
        1,
        size + 1,
        size,
    )
    .chunks_exact(size + 1)
    .flat_map(|row| row.windows(2).map(|p| if p[1] > p[0] { '1' } else { '0' }))
    .collect()
}
fn name_strip(
    im: &RgbImage,
    b: Box4,
    ocr: &mut dyn FnMut(&RgbImage) -> Option<Vec<Row>>,
) -> String {
    let c = sub(
        im,
        [
            (b[0] - 4).max(0),
            (b[1] - 3).max(0),
            (b[2] + 4).min(im.width() as i32 - 1),
            (b[3] + 3).min(im.height() as i32 - 1),
        ],
    );
    let (w, h) = (c.width() as usize, c.height() as usize);
    let enlarged = RgbImage::from_raw(
        (w * 3) as u32,
        (h * 3) as u32,
        resize_pixels(c.as_raw(), w, h, 3, w * 3, h * 3),
    )
    .unwrap();
    let mut rows = ocr(&enlarged).unwrap_or_default();
    rows.sort_by_key(|r| r.0[0]);
    let name = glyphs::name(&rows.iter().map(|r| r.1.as_str()).collect::<String>());
    if norm_name(&name).is_empty() {
        String::new()
    } else {
        name
    }
}

fn recheck_wechat_name(
    name: &str,
    line: &str,
    region: &RgbImage,
    background: [u8; 3],
    ocr: &mut dyn FnMut(&RgbImage) -> Option<Vec<Row>>,
) -> Option<String> {
    let mut chars = name.chars();
    let first = chars.next()?;
    let last = chars.next()?;
    let badge: String = line.chars().filter(|c| !c.is_whitespace()).collect();
    if !('\u{3400}'..='\u{9fff}').contains(&first)
        || !last.is_ascii_alphanumeric()
        || chars.next().is_some()
        || !(badge.ends_with("@微信") || badge.ends_with("＠微信"))
    {
        return None;
    }
    // The same nickname strip can OCR differently with different nearby bubbles.
    let (w, h) = (region.width() + 8, region.height() + 6);
    let mut strip = RgbImage::from_pixel(w, h, Rgb(background));
    image::imageops::replace(&mut strip, region, 4, 3);
    let pixels = resize_pixels(
        strip.as_raw(),
        w as usize,
        h as usize,
        3,
        w as usize * 2,
        h as usize * 2,
    );
    let enlarged = RgbImage::from_raw(w * 2, h * 2, pixels)?;
    let mut rows = ocr(&enlarged)?;
    rows.sort_by_key(|r| r.0[0]);
    let verified: String = rows
        .iter()
        .flat_map(|r| r.1.chars())
        .filter(|c| !c.is_whitespace())
        .collect();
    (verified == format!("{first}@微信") || verified == format!("{first}＠微信"))
        .then(|| first.to_string())
}

// OCR can read the green WeChat label while returning an empty nickname.
// Identify the actual symbol separately from the common label.
fn visual_wechat_name(
    line: &str,
    rows: &[Row],
    region: &RgbImage,
    bounds: Box4,
    background: [u8; 3],
) -> Option<String> {
    let compact: String = line.chars().filter(|c| !c.is_whitespace()).collect();
    if !matches!(compact.as_str(), "@微信" | "＠微信") {
        return None;
    }
    let label_start = rows
        .iter()
        .filter(|(_, text, score)| {
            *score >= 0.4 && text.trim_start().starts_with(['@', '＠'])
        })
        .map(|(b, _, _)| (b[0] - bounds[0]).max(0) as u32)
        .min()?;
    let label_x = region
        .enumerate_pixels()
        .filter(|(x, _, p)| {
            *x >= label_start
                && p[1].saturating_sub(p[0]) > 45
                && p[1].saturating_sub(p[2]) > 30
        })
        .map(|(x, _, _)| x)
        .min()?;
    let (mut left, mut top, mut right, mut bottom) = (label_x, region.height(), 0, 0);
    let mut pixels = 0;
    for (x, y, p) in region.enumerate_pixels().filter(|(x, _, _)| *x < label_x) {
        if super::contrast(p.0, background) < 18 {
            continue;
        }
        left = left.min(x);
        top = top.min(y);
        right = right.max(x);
        bottom = bottom.max(y);
        pixels += 1;
    }
    if pixels < 20 || right.saturating_sub(left) < 5 || bottom.saturating_sub(top) < 5 {
        return None;
    }
    let glyph = sub(region, [left as i32, top as i32, right as i32, bottom as i32]);
    let mut key = Vec::with_capacity(glyph.as_raw().len() + 8);
    key.extend(glyph.width().to_le_bytes());
    key.extend(glyph.height().to_le_bytes());
    key.extend(glyph.as_raw().iter().map(|p| p / 16));
    Some(crate::cursor::fingerprint::visual_sender(&key))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn visual_nickname_uses_the_symbol_and_never_the_common_wechat_label() {
        let background = [243, 246, 251];
        let mut strip = RgbImage::from_pixel(66, 24, Rgb(background));
        let bounds = [14, 40, 79, 63];
        let rows = [([35, 42, 78, 61], "@微信".to_owned(), 0.99)];
        let green = Rgb([22, 160, 71]);
        for y in 4..16 {
            strip.put_pixel(25, y, green);
        }
        assert_eq!(visual_wechat_name("@微信", &rows, &strip, bounds, background), None);

        // A green symbol must not be mistaken for the start of the green label.
        for y in 4..15 {
            for x in 4..13 {
                strip.put_pixel(x, y, green);
            }
        }
        let visual = visual_wechat_name("@微信", &rows, &strip, bounds, background).unwrap();
        assert!(crate::cursor::fingerprint::is_visual_sender(&visual));
        assert_eq!(visual_wechat_name("可乐导演@微信", &rows, &strip, bounds, background), None);
        strip.put_pixel(7, 7, Rgb([68, 20, 170]));
        assert_ne!(
            visual_wechat_name("@微信", &rows, &strip, bounds, background),
            Some(visual)
        );
    }
}
fn flat_photo_gap(im: &RgbImage, bg: [u8; 3], b: Box4, rows: &[Row]) -> bool {
    let [l, t, r, bt] = b;
    if t > bt
        || l > r
        || bt - t > 200
        || rows.iter().any(|v| {
            2 * (t - 2) <= v.0[1] + v.0[3]
                && v.0[1] + v.0[3] <= 2 * (bt + 2)
                && v.0[2] >= l
                && v.0[0] <= r
        })
    {
        return false;
    }
    let mut hist = [[0usize; 256]; 3];
    let mut sums = [0.; 3];
    let mut sq = [0.; 3];
    let n = ((r - l + 1) * (bt - t + 1)) as usize;
    for y in t..=bt {
        for x in l..=r {
            let p = im.get_pixel(x as u32, y as u32);
            for i in 0..3 {
                let v = f64::from(p[i]);
                sums[i] += v;
                sq[i] += v * v;
                hist[i][p[i] as usize] += 1;
            }
        }
    }
    let mut median_dist = 0.0f64;
    for i in 0..3 {
        let mean = sums[i] / n as f64;
        if (sq[i] / n as f64 - mean * mean).max(0.).sqrt() > 2.5 {
            return false;
        }
        let mut count = 0;
        let mut lo = None;
        for (v, &freq) in hist[i].iter().enumerate() {
            count += freq;
            if lo.is_none() && count > (n - 1) / 2 {
                lo = Some(v);
            }
            if count > n / 2 {
                median_dist =
                    median_dist.max((((v + lo.unwrap()) as f64) / 2. - f64::from(bg[i])).abs());
                break;
            }
        }
    }
    median_dist >= 5.0
}
fn combine(
    messages: Vec<ChatMessage>,
    im: &RgbImage,
    layout: &Layout,
    rows: &[Row],
) -> Vec<ChatMessage> {
    let mut out: Vec<ChatMessage> = Vec::new();
    let (x, y) = (layout.chat.left, layout.chat.top);
    for m in messages {
        if let Some(p) = out.last_mut() {
            let (a, b) = (p.bounds, m.bounds);
            if p.kind == "image"
                && m.kind == "image"
                && m.side == p.side
                && (a[0] - b[0]).abs() <= 3
                && (a[2] - b[2]).abs() <= 3
                && b[1] > a[3]
                && flat_photo_gap(
                    im,
                    layout.background,
                    [
                        a[0].max(b[0]) - x,
                        a[3] + 1 - y,
                        a[2].min(b[2]) - x,
                        b[1] - 1 - y,
                    ],
                    rows,
                )
            {
                p.bounds = [a[0], a[1], a[2].max(b[2]), b[3]];
                p.cut |= m.cut;
                p.thumb = Some(sub(im, [a[0] - x, a[1] - y, p.bounds[2] - x, b[3] - y]));
                continue;
            }
        }
        out.push(m);
    }
    out
}

pub(super) fn read(
    im: &RgbImage,
    layout: &Layout,
    ink: &[u8],
    rows: &[Row],
    paper: &BTreeSet<Box4>,
    name_ocr: &mut dyn FnMut(&RgbImage) -> Option<Vec<Row>>,
) -> Result<Vec<ChatMessage>> {
    let (w, h) = (im.width() as i32, im.height() as i32);
    let (x0, y0) = (layout.chat.left, layout.chat.top);
    let mut bands: Vec<(i32, i32)> = vec![];
    for (y, row) in ink.chunks_exact(w as usize).enumerate() {
        if !row.iter().any(|&v| v != 0) {
            continue;
        }
        let y = y as i32;
        if let Some(last) = bands.last_mut() {
            if y - last.1 <= 3 {
                last.1 = y;
                continue;
            }
        }
        bands.push((y, y));
    }
    let mut messages = vec![];
    let mut skip = None;
    for (index, &(top, bottom)) in bands.iter().enumerate() {
        let height = bottom - top;
        if height < 6 || skip.is_some_and(|j| index <= j) {
            continue;
        }
        if let Some((last, l, r, text)) = glyphs::record(im, layout.background, &bands, index, rows)
        {
            skip = Some(last);
            let end = bands[last].1;
            messages.push(ChatMessage {
                side: if (l as f64) < w as f64 * 0.3 {
                    "left"
                } else {
                    "right"
                },
                sender: String::new(),
                kind: "record",
                text,
                bounds: [l + x0, top + y0, r + x0, end + y0],
                thumb: None,
                fingerprint: String::new(),
                cut: top <= 2 || end >= h - 3,
                sender_cut: false,
                extra: json!({}),
            });
            continue;
        }
        let mut left = w;
        let mut right = 0;
        for y in top..=bottom {
            let row = &ink[(y * w) as usize..((y + 1) * w) as usize];
            if let Some(x) = row.iter().position(|&v| v != 0) {
                left = left.min(x as i32);
                right = right.max(row.iter().rposition(|&v| v != 0).unwrap() as i32);
            }
        }
        let mut tiles = paper.iter().filter(|b| b[1] == top && b[3] == bottom);
        if let Some(b) = tiles.next() {
            if tiles.next().is_none() {
                left = b[0];
                right = b[2];
            }
        }
        let bounds = [left, top, right, bottom];
        let mut inside = glyphs::between(rows, top - 3, bottom + 3);
        inside.sort_by_key(|r| (r.0[1].div_euclid(8), r.0[0]));
        let mut text = glyphs::join(&inside);
        let region = sub(im, bounds);
        let st = region::stats(&region, layout.background);
        let (l, r, wf) = (left as f64, right as f64, w as f64);
        let mut side = if l > wf * 0.3 && r < wf * 0.7
            || ((l + r) / 2. - wf / 2.).abs() <= wf * 0.03
                && l > wf * 0.12
                && r < wf * 0.88
                && st.flat > 0.6
        {
            "center"
        } else if l > wf * 0.3 || r > wf * 0.85 && l > wf * 0.15 {
            "right"
        } else {
            "left"
        };
        let document = if height <= 200 {
            crate::cursor::documents::card(&text)
        } else {
            None
        };
        let blue = i32::from(st.main[2]) - i32::from(st.main[0]) > 30;
        if st.dominant > 0.3 && blue && document.is_none() {
            side = "right";
        }
        let mut m = ChatMessage {
            side,
            kind: "other",
            sender: String::new(),
            text: text.clone(),
            bounds: [left + x0, top + y0, right + x0, bottom + y0],
            thumb: None,
            fingerprint: String::new(),
            cut: top <= 2 || bottom >= h - 3,
            sender_cut: false,
            extra: json!({}),
        };
        if side == "left" && height <= 30 && !inside.is_empty() && st.name {
            m.kind = "name";
            m.sender = glyphs::name(&text);
            if norm_name(&m.sender).is_empty() {
                m.sender = name_strip(im, bounds, name_ocr);
                if m.sender.is_empty() && !m.cut {
                    m.sender =
                        visual_wechat_name(&text, &inside, &region, bounds, layout.background)
                            .unwrap_or_default();
                }
            } else if !m.cut
                && let Some(name) =
                    recheck_wechat_name(&m.sender, &text, &region, layout.background, name_ocr)
            {
                m.sender = name;
            }
        } else if side == "left"
            && height <= 30
            && inside.is_empty()
            && left <= 24.max((wf * 0.08) as i32)
            && st.flat > 0.45
            && st.name
        {
            m.kind = "name";
            m.sender = name_strip(im, bounds, name_ocr);
        } else if paper.contains(&bounds) || height >= 60 && st.dominant < 0.35 && st.flat < 0.5 {
            m.kind = "image";
            m.text.clear();
            m.thumb = Some(region.clone());
        } else if let Some(d) = &document {
            m.kind = "text";
            m.text = format!(
                "{}\n{}",
                d["name"].as_str().unwrap(),
                d["label"].as_str().unwrap()
            );
            m.extra["file"] = d.clone();
        }
        let grey = st.main.iter().max().unwrap() - st.main.iter().min().unwrap() < 20;
        if m.kind == "other"
            && height <= 400
            && st.dominant > 0.3
            && (grey || blue)
            && glyphs::emojis(&region, st.main, &mut inside, left, top)?
        {
            text = glyphs::join(&inside);
            m.text = text.clone();
        }
        if m.kind != "image" && m.kind != "name" && document.is_none() && !text.is_empty() {
            m.kind = "text";
            if let Some(q) = glyphs::quote(&region, st.main, &inside, top) {
                m.text = q["reply"].as_str().unwrap().into();
                m.extra["quote"] = q;
            }
        }
        messages.push(m);
    }
    let mut sender = String::new();
    let mut sender_cut = false;
    let mut result = vec![];
    for mut m in combine(messages, im, layout, rows) {
        if m.kind == "name" {
            sender = m.sender;
            sender_cut = m.cut;
            continue;
        }
        if m.side == "left" {
            m.sender = sender.clone();
            m.sender_cut = sender_cut;
        } else if m.side == "center" || crate::cursor::fingerprint::is_visual_sender(&sender) {
            sender.clear();
            sender_cut = false;
        }
        if let Some(thumb) = &m.thumb {
            m.fingerprint = dhash(thumb, 16);
        } else {
            m.fingerprint = text_key(&m.text);
            if let Some(text) = m.extra["quote"]["text"].as_str() {
                m.fingerprint.push('|');
                m.fingerprint.extend(text_key(text).chars().take(20));
            }
        }
        if !m.fingerprint.is_empty() {
            result.push(m);
        }
    }
    Ok(result)
}
