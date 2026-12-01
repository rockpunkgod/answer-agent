use super::*;
use crate::{bottom, desk, ink};
use image::imageops;
static STEM: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^\s*(?:[(（)）]\s*)?(?:([A-D])[.．]?\s*)?(\d{1,2})\s*[.．、]\s*(?:what|how|why|which|who|where|when|according)\b").unwrap()
});
static OPTION: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\s*([A-D])[.．、]\s*\S").unwrap());
fn padded(im: &RgbImage) -> RgbImage {
    let mut out = RgbImage::from_pixel(im.width() + 24, im.height() + 24, Rgb([255; 3]));
    imageops::replace(&mut out, im, 12, 12);
    out
}
fn mask_crop(mask: &GrayImage, [x, y, r, b]: BoxRect) -> GrayImage {
    imageops::crop_imm(mask, x as u32, y as u32, (r - x) as u32, (b - y) as u32).to_image()
}
fn black_under(
    ocr: &mut PageOcr,
    im: &RgbImage,
    mask: &GrayImage,
    b: BoxRect,
    student: &str,
) -> PhotoResult<bool> {
    if !bottom::touches_black(im, mask, b)? {
        return Ok(false);
    }
    let [x, y, r, end] = b;
    let (w, h) = (r - x, end - y);
    let top = (y - h / 12).max(0);
    let down = (end + (f64::from(h) / 16.).round_ties_even() as i32).min(im.height() as i32);
    for pad in [0, w / 8] {
        let area = [
            (x - pad).max(0),
            top,
            (r + pad).min(im.width() as i32),
            down,
        ];
        let student_only = ink::separate(&crop(im, area), &mask_crop(mask, area))?.0;
        if let [(_, s, _)] = ocr.rows(&padded(&student_only), true, false)?.as_slice()
            && s.trim() == student
        {
            return Ok(true);
        }
    }
    Ok(false)
}
fn pair(
    ocr: &mut PageOcr,
    im: &RgbImage,
    mask: &GrayImage,
    boxes: &[BoxRect],
    stem: BoxRect,
    below: i32,
    lines: &[Row],
    student: &str,
) -> PhotoResult<Option<([usize; 2], String)>> {
    let options = lines
        .iter()
        .filter(|(b, _, _)| stem[3] <= b[1] && b[1] < below)
        .filter_map(|(b, t, _)| OPTION.captures(t).map(|c| (c[1].to_string(), *b)))
        .collect::<Vec<_>>();
    if options.len() != 4
        || options
            .iter()
            .map(|(l, _)| l)
            .collect::<BTreeSet<_>>()
            .len()
            != 4
        || !matches!(student, "A" | "B" | "C" | "D")
    {
        return Ok(None);
    }
    let left = options.iter().map(|(_, b)| b[0]).min().unwrap();
    let foot = options.iter().map(|(_, b)| b[3]).max().unwrap();
    let h = options.iter().map(|(_, b)| b[3] - b[1]).max().unwrap();
    let near = boxes
        .iter()
        .enumerate()
        .filter(|(_, b)| {
            left - 4 * h <= b[0]
                && b[0] < stem[0]
                && b[2] <= left
                && stem[1] <= b[1]
                && b[1] < below.min(foot + h)
                && b[3] < below
                && b[3] - b[1] >= h / 2
        })
        .collect::<Vec<_>>();
    let mut matched = Vec::new();
    for &(k, s) in &near {
        for &(j, b) in &near {
            if k == j
                || b[1] < s[3] - h / 3
                || b[1] > s[3] + h
                || b[1] > foot + h
                || b[3] <= foot
                || s[2].min(b[2]) <= s[0].max(b[0])
            {
                continue;
            }
            let glyph = mask_crop(mask, *b);
            let glyph = RgbImage::from_fn(glyph.width(), glyph.height(), |x, y| {
                Rgb([if glyph.get_pixel(x, y)[0] > 0 { 0 } else { 255 }; 3])
            });
            if let Some(l) = desk::read_letter(ocr, &glyph, true)?.filter(|l| l != student)
                && black_under(ocr, im, mask, *s, student)?
            {
                matched.push(([k + 1, j + 1], l));
            }
        }
    }
    Ok(if matched.len() == 1 {
        matched.pop()
    } else {
        None
    })
}
pub(super) fn reconcile(
    ocr: &mut PageOcr,
    v: &mut Value,
    im: &RgbImage,
    mask: &GrayImage,
    boxes: &[BoxRect],
    lines: &[Row],
) -> PhotoResult<Vec<String>> {
    let stems = lines
        .iter()
        .filter_map(|(b, t, _)| {
            STEM.captures(t).map(|m| {
                (
                    m[2].to_string(),
                    m.get(1)
                        .map_or(String::new(), |m| m.as_str().to_uppercase()),
                    *b,
                )
            })
        })
        .collect::<Vec<_>>();
    let all = reading_rows(v);
    let mut consumed = BTreeSet::new();
    let mut warnings = Vec::new();
    let first = rows(&v["looks"])
        .iter()
        .take(2)
        .cloned()
        .collect::<Vec<_>>();
    let observed = first
        .iter()
        .flat_map(|look| rows(&look["materials"]))
        .flat_map(|m| rows(&m["items"]))
        .map(number)
        .collect::<BTreeSet<_>>();
    for (n, prefix, rect) in &stems {
        let owners = all
            .iter()
            .map(|(_, p)| *p)
            .filter(|p| at(v, *p)["number"] == *n)
            .collect::<Vec<_>>();
        let [p] = owners[..] else { continue };
        if stems.iter().filter(|(k, _, _)| k == n).count() != 1 {
            continue;
        }
        let r = at(v, p);
        if truthy(&r["paired_mark_verified"])
            || truthy(&r["frame_region_ids"])
            || truthy(&r["original_uncertain"])
        {
            continue;
        }
        if !prefix.is_empty()
            && !truthy(&r["ids"])
            && !truthy(&r["correction"])
            && r["student"] != *prefix
            && matches!(text(&r["mark"]), "看不清" | "未批改" | "未作答")
        {
            let [x, y, _, b] = *rect;
            let h = b - y;
            let mut local = BTreeSet::new();
            for (w, top, down) in [(5 * h, h / 3, h / 4), (6 * h, h / 2, h / 2)] {
                let region = crop(
                    im,
                    [
                        (x - h / 2).max(0),
                        (y - top).max(0),
                        (x + w).min(im.width() as i32),
                        (b + down).min(im.height() as i32),
                    ],
                );
                for (_, s, _) in ocr.rows(&padded(&region), true, false)? {
                    if let Some(m) = STEM.captures(&s)
                        && &m[2] == n
                        && let Some(l) = m.get(1)
                    {
                        local.insert(l.as_str().to_uppercase());
                    }
                }
            }
            if local.len() == 1 && local.contains(prefix) {
                row(v, p)["student"] = prefix.clone().into();
                warnings.push(format!("印刷第{n}题前的原选字母经行特写复读为 {prefix}。"));
            }
        }
        let below = stems
            .iter()
            .filter(|(_, _, b)| b[1] > rect[3])
            .map(|(_, _, b)| b[1])
            .min()
            .unwrap_or(im.height() as i32);
        if boxes.len() < 2 || !observed.contains(n) {
            continue;
        }
        let r = at(v, p);
        let Some((marks, l)) = pair(
            ocr,
            im,
            mask,
            boxes,
            *rect,
            below,
            lines,
            text(&r["student"]),
        )?
        else {
            continue;
        };
        let allowed = marks.iter().copied().collect();
        if truthy(&r["correction"]) && r["correction"] != l || !ids(r).is_subset(&allowed) {
            continue;
        }
        let owners = all
            .iter()
            .map(|(_, p)| *p)
            .filter(|other| *other != p && !ids(at(v, *other)).is_disjoint(&allowed))
            .collect::<Vec<_>>();
        if owners.iter().any(|&other| {
            let r = at(v, other);
            let k = number(r);
            observed.contains(&k)
                || stems.iter().any(|(n, _, _)| n == &k)
                || !matches!(text(&r["student"]), "" | "?")
                || !ids(r).is_subset(&allowed)
        }) {
            continue;
        }
        extend(
            row(v, p),
            &json!({"mark":"错","correction":l,"ids":marks,"paired_mark_verified":true,"margin_original_verified":true,"evidence":format!("第{n}题四个印刷选项旁，划线下的原选和另写的红笔 {l} 已分色核对。")}),
        );
        consumed.extend(owners);
        warnings.push(format!("第{n}题选项旁的红笔 {l} 已归回本题。"));
    }
    for &(n, p) in &all {
        let r = at(v, p);
        if stems.iter().any(|(k, _, _)| *k == n.to_string())
            || truthy(&r["student"])
            || truthy(&r["ids"])
            || r["mark"] != "未作答"
        {
            continue;
        }
        let re = Regex::new(&format!(r"第\s*{n}\s*题(?:没有|未见|看不到)题干和选项")).unwrap();
        if !stems.is_empty() && first.iter().any(|l| re.is_match(text(&l["note"]))) {
            consumed.insert(p);
            warnings.push(format!(
                "看图提及第{n}题，但原记录明确未见题干和选项，已保留为未定位的题号线索。"
            ));
        }
    }
    if !consumed.is_empty() {
        let mut unlocated = rows(&v["unlocated_grade_rows"]).to_vec();
        for (m, g) in v["materials"]
            .as_array_mut()
            .into_iter()
            .flatten()
            .enumerate()
        {
            let mut retained = Vec::new();
            for (i, r) in rows(&g["items"]).iter().enumerate() {
                if consumed.contains(&(m, i)) {
                    unlocated.push(r.clone())
                } else {
                    retained.push(r.clone())
                }
            }
            g["items"] = retained.into();
        }
        v["unlocated_grade_rows"] = unlocated.into();
    }
    Ok(warnings)
}
