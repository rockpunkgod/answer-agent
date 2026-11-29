//! Match a clipped WeCom thumbnail to an earlier stored full photo.
use crate::{
    checked_papers::{rows, text, truthy},
    ink::grayscale,
    photos::{self, PhotoResult},
};
use image::{GrayImage, RgbImage, imageops};
use regex::Regex;
use serde_json::Value;
use std::{collections::HashSet, path::Path, sync::LazyLock};

unsafe extern "C" {
    fn aa_match_gray(
        image: *const u8,
        w: i32,
        h: i32,
        pattern: *const u8,
        pw: i32,
        ph: i32,
        position: *mut i32,
        score: *mut f32,
    ) -> bool;
}
fn matching(image: &GrayImage, tile: &GrayImage) -> PhotoResult<(u32, u32, f32)> {
    let mut pos = [0; 2];
    let mut score = 0.;
    // SAFETY: both planes are contiguous grayscale and OpenCV receives the exact dimensions.
    let ok = unsafe {
        aa_match_gray(
            image.as_ptr(),
            image.width().try_into()?,
            image.height().try_into()?,
            tile.as_ptr(),
            tile.width().try_into()?,
            tile.height().try_into()?,
            pos.as_mut_ptr(),
            &mut score,
        )
    };
    if !ok {
        return Err("照片裁边匹配失败".into());
    }
    Ok((pos[0].try_into()?, pos[1].try_into()?, score))
}

pub fn score(fragment: &RgbImage, paper: &RgbImage) -> PhotoResult<f64> {
    let width = fragment.width();
    let height = (f64::from(paper.height()) * f64::from(width) / f64::from(paper.width()))
        .round_ties_even() as u32;
    if width < 80 || fragment.height() < 40 || height < fragment.height() + 12 || height > 3000 {
        return Ok(0.0);
    }
    let gris = |v: &RgbImage| v.pixels().map(grayscale).collect::<Vec<_>>();
    let page = GrayImage::from_raw(
        width,
        height,
        photos::resize_lanczos(
            &gris(paper),
            paper.width() as usize,
            paper.height() as usize,
            1,
            width as usize,
            height as usize,
        ),
    )
    .unwrap();
    let fragment = GrayImage::from_raw(width, fragment.height(), gris(fragment)).unwrap();
    let crop = imageops::crop_imm(&fragment, 4, 4, width - 8, fragment.height() - 8).to_image();
    let (x, y, best) = matching(&page, &crop)?;
    if f64::from(best) < 0.90 {
        return Ok(0.0);
    }
    let mut start = 0;
    for i in 0..3 {
        let step = crop.width() / 3 + u32::from(i < crop.width() % 3);
        let sample = imageops::crop_imm(&crop, start, 0, step, crop.height()).to_image();
        let copy = imageops::crop_imm(&page, x + start, y, step, crop.height()).to_image();
        let n = sample.as_raw().len() as f64;
        let mean = sample.as_raw().iter().map(|v| f64::from(*v)).sum::<f64>() / n;
        let var = sample
            .as_raw()
            .iter()
            .map(|v| (f64::from(*v) - mean).powi(2))
            .sum::<f64>()
            / n;
        if var.sqrt() < 9. || matching(&sample, &copy)?.2 < 0.90 {
            return Ok(0.0);
        }
        start += step;
    }
    Ok(f64::from(best))
}

pub fn restore_crops(pictures: &mut [Value], own_ids: &HashSet<i64>, thumbs_dir: &Path) {
    let own = |p: &Value| {
        p["question_id"]
            .as_i64()
            .is_some_and(|i| own_ids.contains(&i))
    };
    let originals: Vec<_> = pictures
        .iter()
        .filter(|p| own(p) && truthy(&p["image_path"]))
        .cloned()
        .collect();
    let thumb = |p: &Value| photos::load(&thumbs_dir.join(format!("{}.png", p["id"])));
    for part in pictures
        .iter_mut()
        .filter(|p| own(p) && !truthy(&p["image_path"]))
    {
        let Ok(fragment) = thumb(part) else {
            continue;
        };
        let mut hits: Vec<(&str, f64, &Value)> = Vec::new();
        for prior in &originals {
            if prior["question_id"].as_i64() > part["question_id"].as_i64() {
                continue;
            }
            let path = text(&prior["image_path"]);
            let Ok(preview) = thumb(prior) else {
                continue;
            };
            let Ok(s) = score(&fragment, &preview) else {
                continue;
            };
            if s == 0.0 {
                continue;
            }
            let hit = hits.iter().position(|(p, _, _)| *p == path);
            if hit.is_some_and(|i| s <= hits[i].1) {
                continue;
            }
            if !photos::load(Path::new(path)).is_ok_and(|p| photos::same_picture(&p, &preview)) {
                continue;
            }
            if let Some(i) = hit {
                hits[i] = (path, s, prior);
            } else {
                hits.push((path, s, prior));
            }
        }
        hits.sort_by(|a, b| b.1.total_cmp(&a.1));
        let Some(&(_, s, source)) = hits.first() else {
            continue;
        };
        if s < 0.97 || hits.get(1).is_some_and(|(_, other, _)| s - other < 0.05) {
            continue;
        }
        part["image_path"] = source["image_path"].clone();
        if truthy(&source["text"]) {
            part["text"] = source["text"].clone();
        } else if !truthy(&part["text"]) {
            part["text"] = "".into();
        }
        part["crop_source_id"] = source["id"].clone();
        part["crop_source_question"] = source["question_id"].clone();
    }
}

pub fn bind_cloze_pages<F>(question: &Value, tasks: &mut [Value], question_numbers: F)
where
    F: Fn(&str) -> HashSet<i32>,
{
    static LONG_WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new("[a-z]{4,}").unwrap());
    static NUMBER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\d{1,2}").unwrap());
    let catalog = rows(&question["image_catalog"]);
    for task in tasks.iter_mut().filter(|t| t["type"] == "完形填空") {
        let requested = question_numbers(text(&task["targets"]));
        let selected = rows(&task["images"]).to_vec();
        for crop in catalog {
            let batch = &crop["crop_source_question"];
            if !truthy(batch)
                || *batch == question["id"]
                || !selected.contains(&crop["image_number"])
            {
                continue;
            }
            let initial = text(&crop["text"]).to_lowercase();
            let start: HashSet<_> = LONG_WORD
                .find_iter(&initial)
                .take(24)
                .map(|m| m.as_str())
                .collect();
            let mut pages = Vec::new();
            for p in catalog.iter().filter(|p| {
                p["question_id"] == *batch
                    && p["id"].as_i64().unwrap_or_default()
                        < crop["crop_source_id"].as_i64().unwrap_or_default()
            }) {
                let s = text(&p["text"]).to_lowercase();
                let words: Vec<_> = LONG_WORD.find_iter(&s).map(|m| m.as_str()).collect();
                let tail: HashSet<_> = words.iter().rev().take(24).copied().collect();
                let nums: HashSet<i32> = NUMBER
                    .find_iter(&s)
                    .filter(|m| {
                        (m.start() == 0 || !s.as_bytes()[m.start() - 1].is_ascii_alphanumeric())
                            && (m.end() == s.len()
                                || !s.as_bytes()[m.end()].is_ascii_alphanumeric())
                    })
                    .filter_map(|m| m.as_str().parse().ok())
                    .collect();
                if !requested.is_empty()
                    && requested.is_subset(&nums)
                    && tail.intersection(&start).count() >= 6
                {
                    pages.push(p["image_number"].clone());
                }
            }
            if let [page] = pages.as_slice()
                && let Some(images) = task["images"].as_array_mut()
                && !images.contains(page)
            {
                images.insert(0, page.clone());
            }
        }
    }
}
