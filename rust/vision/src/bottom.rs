use crate::{
    desk::read_letter,
    detector::PageOcr,
    ink::{BoxRect, Ink, components, grayscale, morph, separate},
    photos::PhotoResult,
};
use image::{GrayImage, Luma, Rgb, RgbImage, imageops};
use regex::Regex;
use std::{collections::HashSet, sync::LazyLock};

static STEM: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^\s*(?:[(（)）]\s*)?(?:([A-D])[.．]?\s*)?(\d{1,2})\s*[.．、]\s*(?:what|how|why|which|who|where|when|according)\b").unwrap()
});
static OPTION: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:^|\s)([A-D])[.．、]\s*\S").unwrap());

pub struct Correction {
    pub number: String,
    pub student: String,
    pub letter: String,
    pub boxes: [BoxRect; 2],
}

pub fn apply(result: &mut serde_json::Value, correction: Option<&Correction>, first_id: i64) {
    use crate::checked_papers::{extend, remove, rows, text, truthy};
    use serde_json::{Value, json};
    result["bottom_ink_checked"] = true.into();
    let Some(c) = correction else {
        return;
    };
    let ids = [Value::from(first_id), Value::from(first_id + 1)];
    let n = &c.number;
    result["red_marks"] = ids[1].clone();
    result["bottom_ink_boxes"] = json!(c.boxes);
    let Some(groups) = result["materials"].as_array_mut() else {
        return;
    };
    let mut matches = Vec::new();
    for (i, group) in groups
        .iter()
        .enumerate()
        .filter(|(_, g)| matches!(text(&g["type"]), "阅读理解" | "其他"))
    {
        for (j, row) in rows(&group["items"]).iter().enumerate() {
            if row["number"] == *n {
                matches.push((i, j));
            }
        }
    }
    let [owner] = matches.as_slice() else {
        return;
    };
    let row = &mut groups[owner.0]["items"][owner.1];
    if truthy(&row["frame_region_ids"])
        || truthy(&row["paired_mark_verified"])
            && rows(&row["ids"]).iter().any(|v| !ids.contains(v))
    {
        return;
    }
    extend(
        row,
        &json!({"student":c.student,"correction":c.letter,"mark":"错","ids":ids,
        "evidence":format!("印刷第{n}题旁的原选被红线划过，下方另写红笔订正，两处分别从原图与分色图核实。"),
        "paired_mark_verified":true,"margin_original_verified":true,"bottom_pair_verified":true}),
    );
    remove(row, "original_uncertain");
    remove(row, "correction_unclear");
    for (i, group) in groups
        .iter_mut()
        .enumerate()
        .filter(|(_, g)| matches!(text(&g["type"]), "阅读理解" | "其他"))
    {
        if let Some(items) = group["items"].as_array_mut() {
            for (j, r) in items.iter_mut().enumerate() {
                let claimed = rows(&r["ids"]);
                if (i, j) != *owner
                    && !claimed.is_empty()
                    && claimed.iter().all(|id| ids.contains(id))
                    && !truthy(&r["paired_mark_verified"])
                {
                    extend(
                        r,
                        &json!({"mark":"看不清","correction":"","ids":[],"evidence":format!("该红笔位于印刷第{n}题，此题批改待核。")}),
                    );
                }
            }
        }
    }
}

fn image_crop(image: &RgbImage, b: BoxRect) -> RgbImage {
    imageops::crop_imm(
        image,
        b[0] as u32,
        b[1] as u32,
        (b[2] - b[0]) as u32,
        (b[3] - b[1]) as u32,
    )
    .to_image()
}
fn mask_crop(image: &GrayImage, b: BoxRect) -> GrayImage {
    imageops::crop_imm(
        image,
        b[0] as u32,
        b[1] as u32,
        (b[2] - b[0]) as u32,
        (b[3] - b[1]) as u32,
    )
    .to_image()
}

fn joined(mask: &GrayImage, s: BoxRect, g: BoxRect) -> PhotoResult<bool> {
    let x = s[0].min(g[0]);
    let y = s[1].min(g[1]);
    let crop = mask_crop(mask, [x, y, s[2].max(g[2]), s[3].max(g[3])]);
    let (labels, _) = components(&morph(&crop, 15, 9, false)?)?;
    let w = crop.width() as usize;
    let component = |b: BoxRect| {
        let mut ids = HashSet::new();
        for yy in b[1]..b[3] {
            for xx in b[0]..b[2] {
                if mask.get_pixel(xx as u32, yy as u32)[0] != 0 {
                    ids.insert(labels[(yy - y) as usize * w + (xx - x) as usize]);
                }
            }
        }
        ids
    };
    let strike = component(s);
    let glyph = component(g);
    Ok(labels[(crop.height() as usize - 1) * w..]
        .iter()
        .any(|id| strike.contains(id) && glyph.contains(id)))
}

pub(crate) fn diagonal(ink: &GrayImage) -> bool {
    let mut v = [0.0; 6];
    for (x, y, p) in ink.enumerate_pixels() {
        if p[0] != 0 {
            let (x, y) = (f64::from(x), f64::from(y));
            v[0] += 1.0;
            v[1] += x;
            v[2] += y;
            v[3] += x * x;
            v[4] += y * y;
            v[5] += x * y;
        }
    }
    let [n, sx, sy, sxx, syy, sxy] = v;
    n > 0.0 && n*sxx>sx*sx && n*syy>sy*sy &&
        (n*sxy-sx*sy)/((n*sxx-sx*sx)*(n*syy-sy*sy)).sqrt()>0.90
}
pub fn touches_black(image: &RgbImage, mask: &GrayImage, box_: BoxRect) -> PhotoResult<bool> {
    let ink = mask_crop(mask, box_);
    if !diagonal(&ink) { return Ok(false) }
    strike_hits_dark(image, &ink, box_)
}
pub(crate) fn strike_hits_dark(image:&RgbImage, ink:&GrayImage, box_:BoxRect)->PhotoResult<bool>{
    let (w,h)=ink.dimensions();
    let im = image_crop(image, box_);
    let mut gris: Vec<u8> = im.pixels().map(grayscale).collect();
    gris.sort_unstable();
    let n = gris.len();
    let med = (u16::from(gris[(n - 1) / 2]) + u16::from(gris[n / 2])) as f64 / 2.0;
    let dark = GrayImage::from_fn(w, h, |x, y| {
        Luma([u8::from(
            f64::from(grayscale(im.get_pixel(x, y))) < med - 45.0 && ink.get_pixel(x, y)[0] == 0,
        )])
    });
    let near = morph(&dark, 7, 7, false)?;
    let mut count = 0;
    for yy in h / 5..4 * h / 5 {
        for xx in w / 5..4 * w / 5 {
            if near.get_pixel(xx, yy)[0] != 0 && ink.get_pixel(xx, yy)[0] != 0 {
                count += 1;
            }
        }
    }
    Ok(count >= 10)
}

pub fn find(ocr: &mut PageOcr, image: &RgbImage, ink: &Ink) -> PhotoResult<Option<Correction>> {
    let mask = &ink.mask;
    let (w, h) = mask.dimensions();
    if ink.colour != "红" || h == 0 || !mask.rows().next_back().unwrap().any(|p| p[0] != 0) {
        return Ok(None);
    }
    let (_, components) = components(mask)?;
    let boxes: Vec<_> = components
        .iter()
        .skip(1)
        .filter(|s| {
            let [x, y, r, b] = s.bbox;
            s.area >= 30 && (r - x).max(b - y) >= 12 && x > 0 && r < w as i32
        })
        .map(|s| s.bbox)
        .collect();
    let mut pairs = Vec::new();
    for &g in boxes.iter().filter(|b| b[3] == h as i32) {
        for &s in boxes.iter().filter(|b| b[3] < h as i32) {
            if s[1] < g[1]
                && (s[2] - g[0]).abs() <= g[2] - g[0]
                && (s[3] - g[1]).abs() <= (g[3] - g[1]) / 2
                && joined(mask, s, g)?
                && touches_black(image, mask, s)?
            {
                pairs.push((s, g));
            }
        }
    }
    if pairs.is_empty() {
        return Ok(None);
    }
    let rows = ocr.rows(image, true, false)?;
    let stems: Vec<_> = rows
        .iter()
        .filter_map(|(b, t, _)| STEM.captures(t).map(|m| (m[2].to_string(), *b)))
        .collect();
    let mut observed = Vec::new();
    for (s, g) in pairs {
        let owners: Vec<_> = stems
            .iter()
            .filter(|(_, b)| {
                2 * b[1] <= s[1] + s[3] && s[1] + s[3] <= 2 * b[3] && s[0] < b[0] && b[0] < s[2]
            })
            .collect();
        let [(key, owner)] = &owners[..] else {
            continue;
        };
        if stems.iter().any(|(_, b)| b[1] > owner[3]) {
            continue;
        }
        let choices: Vec<_> = rows
            .iter()
            .filter(|(b, _, _)| b[1] >= owner[1])
            .flat_map(|(b, t, _)| {
                OPTION
                    .captures_iter(t)
                    .map(move |m| (m[1].as_bytes()[0], b))
            })
            .collect();
        let mut sorted: Vec<_> = choices.iter().map(|(key, _)| *key).collect();
        sorted.sort();
        if sorted != b"ABCD" {
            continue;
        }
        let first = choices.iter().find(|(k, _)| *k == b'A').unwrap().1;
        let size = owner[3] - owner[1];
        if !(first[0] - size..=first[0] + size).contains(&g[0])
            || !(first[1]..=2 * first[3] - first[1]).contains(&g[1])
        {
            continue;
        }
        let glyph = mask_crop(mask, g);
        let red = RgbImage::from_fn(glyph.width(), glyph.height(), |x, y| {
            Rgb([if glyph.get_pixel(x, y)[0] != 0 {
                0
            } else {
                255
            }; 3])
        });
        let Some(letter) = read_letter(ocr, &red, false)? else {
            continue;
        };
        if read_letter(ocr, &image_crop(image, g), false)?.as_deref() != Some(letter.as_str()) {
            continue;
        }
        let bh = s[3] - s[1];
        let bw = s[2] - s[0];
        let region = [
            (s[0] - bw / 12).max(0),
            (s[1] - bh / 10).max(0),
            s[2],
            (s[3] + bh / 3).min(h as i32),
        ];
        let (black, _) = separate(&image_crop(image, region), &mask_crop(mask, region))?;
        if let Some(original) = read_letter(ocr, &black, true)?
            && original != letter
        {
            observed.push(Correction {
                number: key.clone(),
                student: original,
                letter,
                boxes: [s, g],
            });
        }
    }
    Ok(if observed.len() == 1 {
        observed.pop()
    } else {
        None
    })
}
