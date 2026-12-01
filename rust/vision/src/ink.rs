use crate::photos::PhotoResult;
use image::{GrayImage, Rgb, RgbImage};

unsafe extern "C" {
    fn aa_morph(
        src: *const u8,
        w: i32,
        h: i32,
        dst: *mut u8,
        kw: i32,
        kh: i32,
        close: bool,
    ) -> bool;
    fn aa_components(src: *const u8, w: i32, h: i32, labels: *mut i32) -> i32;
    fn aa_smooth_paper(
        src: *const u8,
        w: i32,
        h: i32,
        small: *mut u8,
        sw: i32,
        sh: i32,
        large: *mut u8,
    ) -> bool;
    fn aa_inpaint(src: *const u8, mask: *const u8, w: i32, h: i32, dst: *mut u8) -> bool;
}

pub type BoxRect = [i32; 4];
#[derive(Clone)]
pub struct Ink {
    pub mask: GrayImage,
    pub colour: &'static str,
    pub recovered_sparse: bool,
}
#[derive(Clone)]
pub(crate) struct Component {
    pub bbox: BoxRect,
    pub area: usize,
}

pub(crate) fn grayscale(p: &Rgb<u8>) -> u8 {
    ((19595 * u32::from(p[0]) + 38470 * u32::from(p[1]) + 7471 * u32::from(p[2]) + 32768) >> 16)
        as u8
}

fn med(hist: &[usize; 256], n: usize) -> f64 {
    if n == 0 {
        return f64::NAN;
    }
    let mut total = 0;
    let mut lower = 0;
    let mut set = false;
    for (i, &count) in hist.iter().enumerate() {
        total += count;
        if !set && total > (n - 1) / 2 {
            lower = i;
            set = true;
        }
        if total > n / 2 {
            return (lower + i) as f64 * 0.5;
        }
    }
    unreachable!()
}

pub(crate) fn morph(mask: &GrayImage, kw: i32, kh: i32, close: bool) -> PhotoResult<GrayImage> {
    let (w, h) = mask.dimensions();
    let mut dst = GrayImage::new(w, h);
    // SAFETY: the source and destination are disjoint packed, equally-sized 8-bit planes.
    if !unsafe {
        aa_morph(
            mask.as_ptr(),
            w.try_into()?,
            h.try_into()?,
            dst.as_mut_ptr(),
            kw,
            kh,
            close,
        )
    } {
        return Err("morphology failed".into());
    }
    Ok(dst)
}

pub(crate) fn components(mask: &GrayImage) -> PhotoResult<(Vec<i32>, Vec<Component>)> {
    let (w, h) = mask.dimensions();
    let mut labels = vec![0; mask.as_raw().len()];
    // SAFETY: one output i32 label per source pixel.
    let count = unsafe {
        aa_components(
            mask.as_ptr(),
            w.try_into()?,
            h.try_into()?,
            labels.as_mut_ptr(),
        )
    };
    if count < 0 {
        return Err("component labeling failed".into());
    }
    let mut stats = vec![
        Component {
            bbox: [w as i32, h as i32, 0, 0],
            area: 0
        };
        count as usize
    ];
    for (i, &label) in labels.iter().enumerate() {
        let stat = &mut stats[label as usize];
        let x = (i % w as usize) as i32;
        let y = (i / w as usize) as i32;
        let r = &mut stat.bbox;
        r[0] = r[0].min(x);
        r[1] = r[1].min(y);
        r[2] = r[2].max(x + 1);
        r[3] = r[3].max(y + 1);
        stat.area += 1;
    }
    Ok((labels, stats))
}

fn plane(w: u32, h: u32, values: impl IntoIterator<Item = u8>) -> GrayImage {
    GrayImage::from_raw(w, h, values.into_iter().collect()).unwrap()
}

pub(crate) fn hysteresis(w: u32, h: u32, score: &[f64], extra: &[bool]) -> PhotoResult<GrayImage> {
    let weak = plane(
        w,
        h,
        score
            .iter()
            .zip(extra)
            .map(|(s, e)| u8::from(*s > 16.0 && *e)),
    );
    let closed = morph(&weak, 3, 3, true)?;
    let (labels, stats) = components(&closed)?;
    let mut cores = vec![0; stats.len()];
    for ((s, p), &k) in score.iter().zip(closed.as_raw()).zip(&labels) {
        if *s > 30.0 && *p > 0 {
            cores[k as usize] += 1;
        }
    }
    cores[0] = 0;
    morph(
        &plane(
            w,
            h,
            labels.iter().map(|k| u8::from(cores[*k as usize] >= 12)),
        ),
        3,
        3,
        false,
    )
}

pub fn red_marks(mask: &GrayImage) -> PhotoResult<Vec<BoxRect>> {
    let (w, h) = mask.dimensions();
    let joined = morph(mask, 15, 9, false)?;
    let (labels, stats) = components(&joined)?;
    let mut count = vec![0; stats.len()];
    for (&p, &k) in mask.as_raw().iter().zip(&labels) {
        count[k as usize] += u32::from(p != 0);
    }
    let boxes: Vec<_> = stats
        .iter()
        .enumerate()
        .skip(1)
        .filter(|(k, s)| {
            count[*k] >= 30 && (s.bbox[2] - s.bbox[0]).max(s.bbox[3] - s.bbox[1]) >= 12
        })
        .map(|(_, s)| s.bbox)
        .collect();
    let mut outside: Vec<bool> = boxes
        .iter()
        .map(|b| b[0] <= 0 || b[1] <= 0 || b[2] >= w as i32 || b[3] >= h as i32)
        .collect();
    loop {
        let mut changed = false;
        for (i, b) in boxes.iter().enumerate() {
            if outside[i] {
                continue;
            }
            if boxes.iter().zip(&outside).any(|(a, flag)| {
                *flag
                    && b[0] <= a[2] + 4
                    && a[0] <= b[2] + 4
                    && b[1] <= a[3] + 4
                    && a[1] <= b[3] + 4
            }) {
                outside[i] = true;
                changed = true;
            }
        }
        if !changed {
            break;
        }
    }
    let mut result: Vec<_> = boxes
        .into_iter()
        .zip(outside)
        .filter_map(|(b, out)| (!out).then_some(b))
        .collect();
    result.sort_by_key(|b| (b[1] / 40, b[0]));
    Ok(result)
}

fn tinted(image: &RgbImage, bias: [f64; 3], name: &str) -> (Vec<f64>, Vec<bool>) {
    let [pr, pg, pb] = bias;
    image
        .pixels()
        .map(|p| {
            let [r, g, b] = p.0.map(f64::from);
            match name {
                "红" => (
                    r - g.max(b) - (pr - pg.max(pb)),
                    r > 80.0 && r - g > 1.3 * (g - b).abs(),
                ),
                "绿" => (g - r.max(b) - (pg - pr.max(pb)), g > 70.0),
                "紫" => (r.min(b) - g - (pr.min(pb) - pg), b > 0.7 * r && r > 0.6 * b),
                _ => (b - r.max(g) - (pb - pr.max(pg)), b > 60.0),
            }
        })
        .unzip()
}

fn mark_count(mask: &GrayImage) -> usize {
    mask.as_raw().iter().map(|&p| usize::from(p != 0)).sum()
}

fn beside(
    image: &RgbImage,
    tint: &[f64],
    mask: &GrayImage,
    max_h: f64,
) -> PhotoResult<Option<GrayImage>> {
    let boxes = red_marks(mask)?;
    if boxes.is_empty() {
        return Ok(None);
    }
    let (w, h) = image.dimensions();
    let gray: Vec<_> = image.pixels().map(grayscale).collect();
    let mut hist = [0; 256];
    for &v in &gray {
        hist[usize::from(v)] += 1;
    }
    let paper = med(&hist, gray.len());
    let near = morph(
        &plane(w, h, tint.iter().map(|s| u8::from(*s > 8.0))),
        5,
        5,
        false,
    )?;
    let black = plane(
        w,
        h,
        gray.iter()
            .zip(near.as_raw())
            .map(|(&v, &n)| u8::from(v < 110 && n == 0)),
    );
    let (labels, stats) = components(&black)?;
    let mut heights: Vec<_> = stats
        .iter()
        .skip(1)
        .map(|s| s.bbox[3] - s.bbox[1])
        .filter(|h| (6..=60).contains(h))
        .collect();
    heights.sort_unstable();
    let n = heights.len();
    let glyph = if n == 0 {
        20.0
    } else {
        f64::from(heights[(n - 1) / 2] + heights[n / 2]) * 0.5
    };
    let mut tints = vec![0.0; stats.len()];
    for (&k, &v) in labels.iter().zip(tint) {
        tints[k as usize] += v;
    }
    let letters: Vec<_> = stats
        .iter()
        .enumerate()
        .skip(1)
        .filter_map(|(i, s)| {
            let [x, y, r, b] = s.bbox;
            let ww = f64::from(r - x);
            (f64::from(b - y) >= 2.2 * glyph
                && 0.8 * glyph <= ww
                && ww <= 12.0 * glyph
                && tints[i] < 6.0 * s.area as f64)
                .then_some(s.bbox)
        })
        .collect();
    let mut out = GrayImage::new(w, h);
    for b in boxes {
        let mut hist = [0; 256];
        let mut n = 0;
        for y in (b[1] - 25).max(0)..(b[3] + 25).min(h as i32) {
            for x in (b[0] - 25).max(0)..(b[2] + 25).min(w as i32) {
                hist[gray[(y * w as i32 + x) as usize] as usize] += 1;
                n += 1;
            }
        }
        if med(&hist, n) < 0.85 * paper {
            continue;
        }
        let bh = b[3] - b[1];
        if letters.iter().any(|a| {
            let ah = a[3] - a[1];
            let ratio = f64::from(bh) / f64::from(ah);
            f64::from(b[3].min(a[3]) - b[1].max(a[1])) >= 0.5 * f64::from(bh.min(ah))
                && f64::from((a[0] - b[2]).max(b[0] - a[2]).max(0)) <= 2.5 * f64::from(bh.max(ah))
                && (0.6..=max_h).contains(&ratio)
        }) {
            for y in b[1]..b[3] {
                for x in b[0]..b[2] {
                    let i = (y * w as i32 + x) as usize;
                    out.as_mut()[i] |= mask.as_raw()[i];
                }
            }
        }
    }
    Ok((mark_count(&out) > 0).then_some(out))
}

pub(crate) fn paper_estimate(image: &RgbImage) -> PhotoResult<(RgbImage, RgbImage)> {
    let (w, h) = image.dimensions();
    let mut small = RgbImage::new((w / 8).max(1), (h / 8).max(1));
    let mut large = RgbImage::new(w, h);
    // SAFETY: tightly packed RGB data and destination sizes match the supplied dimensions.
    if !unsafe {
        aa_smooth_paper(
            image.as_ptr(),
            w.try_into()?,
            h.try_into()?,
            small.as_mut_ptr(),
            small.width().try_into()?,
            small.height().try_into()?,
            large.as_mut_ptr(),
        )
    } {
        return Err("paper estimate failed".into());
    }
    Ok((small, large))
}

fn sparse(
    image: &RgbImage,
    seed: &GrayImage,
    score: &[f64],
    extra: &[bool],
) -> PhotoResult<Option<GrayImage>> {
    let (w, h) = image.dimensions();
    let (_, paper) = paper_estimate(image)?;
    let linear: [f32; 256] = std::array::from_fn(|i| {
        let s = i as f32 / 255.0;
        if s <= 0.04045 {
            s / 12.92
        } else {
            ((s + 0.055) / 1.055).powf(2.4)
        }
    });
    let weak = morph(
        &plane(
            w,
            h,
            score
                .iter()
                .zip(extra)
                .map(|(&s, &e)| u8::from(s > 16.0 && e)),
        ),
        3,
        3,
        false,
    )?;
    let (tint, flags): (Vec<_>, Vec<_>) = image
        .pixels()
        .zip(paper.pixels())
        .zip(weak.as_raw())
        .map(|((p, bg), &weak)| {
            let ratio: [f32; 3] =
                std::array::from_fn(|i| linear[p[i] as usize] / linear[bg[i] as usize].max(1e-6));
            let peak = ratio[0].max(ratio[1]).max(ratio[2]).max(1e-6);
            let [r, g, b] = ratio.map(|v| f64::from((255.0 * v / peak) as i16));
            (
                r - g.max(b),
                weak > 0 && r > 80.0 && r - g > 1.3 * (g - b).abs(),
            )
        })
        .unzip();
    let mask = hysteresis(w, h, &tint, &flags)?;
    let keep = beside(image, &tint, &mask, 2.5)?;
    Ok(keep
        .filter(|m| {
            m.as_raw()
                .iter()
                .zip(seed.as_raw())
                .any(|(&a, &b)| a != 0 && b != 0)
        })
        .map(|_| mask))
}

pub fn detect(image: &RgbImage) -> PhotoResult<Ink> {
    let (w, h) = image.dimensions();
    let n = w as usize * h as usize;
    let mut hist = [[0; 256]; 3];
    for p in image.pixels() {
        for c in 0..3 {
            hist[c][usize::from(p[c])] += 1;
        }
    }
    let bias = hist.map(|ch| med(&ch, n));
    let mut red = None;
    let mut best = None;
    let mut bestcount = 0;
    for name in ["红", "绿", "紫"] {
        let (score, extra) = tinted(image, bias, name);
        let mask = hysteresis(w, h, &score, &extra)?;
        let size = mark_count(&mask);
        if f64::from(size as u32) / (n as f64) > 0.0002 && (best.is_none() || size > bestcount * 2)
        {
            bestcount = size;
            best = Some(Ink {
                mask: mask.clone(),
                colour: name,
                recovered_sparse: false,
            });
        }
        if name == "红" {
            red = Some((mask, score, extra));
        }
    }
    let (red, score, extra) = red.unwrap();
    if let Some(selected) = best {
        if selected.colour != "红"
            && mark_count(&red) > 0
            && beside(image, &score, &red, 2.5)?.is_some()
        {
            return Ok(Ink {
                mask: red,
                colour: "红",
                recovered_sparse: false,
            });
        }
        return Ok(selected);
    }
    let (blue_score, blue_extra) = tinted(image, bias, "蓝");
    let blue = hysteresis(w, h, &blue_score, &blue_extra)?;
    if let Some(mask) = beside(image, &blue_score, &blue, 1.7)? {
        return Ok(Ink {
            mask,
            colour: "蓝",
            recovered_sparse: false,
        });
    }
    if mark_count(&red) > 0
        && !red_marks(&red)?.is_empty()
        && let Some(mask) = sparse(image, &red, &score, &extra)?
    {
        return Ok(Ink {
            mask,
            colour: "红",
            recovered_sparse: true,
        });
    }
    Ok(Ink {
        mask: GrayImage::new(w, h),
        colour: "",
        recovered_sparse: false,
    })
}

pub fn separate(image: &RgbImage, mask: &GrayImage) -> PhotoResult<(RgbImage, RgbImage)> {
    let (w, h) = image.dimensions();
    if mask.dimensions() != (w, h) {
        return Err("mask/image size mismatch".into());
    }
    let wide = morph(mask, 5, 5, false)?;
    let mut student = RgbImage::new(w, h);
    // SAFETY: all input and output buffers have the same width and height; strides match their channel counts.
    if !unsafe {
        aa_inpaint(
            image.as_ptr(),
            wide.as_ptr(),
            w.try_into()?,
            h.try_into()?,
            student.as_mut_ptr(),
        )
    } {
        return Err("inpaint failed".into());
    }
    let red = RgbImage::from_fn(w, h, |x, y| {
        if mask.get_pixel(x, y)[0] > 0 {
            Rgb([215, 0, 0])
        } else {
            let v = (255.0 - (255.0 - f64::from(grayscale(image.get_pixel(x, y)))) * 0.22) as u8;
            Rgb([v; 3])
        }
    });
    Ok((student, red))
}

pub fn photo_ink(path: &std::path::Path, side: u32) -> PhotoResult<Ink> {
    let raw = crate::photos::decode_orientation(&std::fs::read(path)?, false)?;
    detect(&crate::photos::thumbnail(&raw, side))
}

pub fn has_marks(
    ocr: &mut crate::detector::PageOcr,
    path: &std::path::Path,
    side: u32,
) -> PhotoResult<bool> {
    let observed = photo_ink(path, side)?;
    let boxes = red_marks(&observed.mask)?;
    let red = observed.colour == "红";
    let barrel = red && crate::desk::barrel(&observed.mask, &boxes)?;
    let edge = || {
        let (w, h) = observed.mask.dimensions();
        (0..w).any(|x| observed.mask[(x, 0)][0] != 0 || observed.mask[(x, h - 1)][0] != 0)
            || (0..h).any(|y| observed.mask[(0, y)][0] != 0 || observed.mask[(w - 1, y)][0] != 0)
    };
    if !barrel && (!boxes.is_empty() || !red || !edge()) {
        return Ok(!boxes.is_empty());
    }
    let raw = crate::photos::load(path)?;
    let (_, upright) = ocr.upright(&raw)?;
    let page = crate::photos::thumbnail(&upright, 2048);
    let mut ink = detect(&page)?;
    let desk = crate::desk::recover(ocr, &page, &mut ink)?;
    if barrel {
        if let Some(info) = desk {
            return Ok(!info.boxes.is_empty());
        }
        if !boxes.is_empty() {
            return Ok(true);
        }
    }
    Ok(crate::bottom::find(ocr, &page, &ink)?.is_some())
}

pub fn can_reuse_grade(prior: &serde_json::Value, path: &std::path::Path) -> PhotoResult<bool> {
    if prior["status"] != "GRADED" || !prior["materials"].is_array() {
        return Ok(false);
    }
    if prior["red_marks"] != 0 || crate::checked_papers::truthy(&prior["sparse_red_checked"]) {
        return Ok(true);
    }
    Ok(!photo_ink(path, 1600)?.recovered_sparse)
}
