use crate::{
    ocr::{Recognizer, environment, native_session, resize_rgb},
    photos::PhotoResult,
};
use blake2::{Blake2b, Digest, digest::consts::U16};
use geo_clipper::{ClipperInt, EndType, JoinType};
use geo_types::{Coord, LineString, Polygon};
use image::{Rgb, RgbImage, imageops};
use ort::{session::Session, value::Tensor};
use std::collections::VecDeque;
use std::path::Path;

pub type Quad = [[f32; 2]; 4];
pub type Row = ([i32; 4], String, f64);
pub struct Regions {
    pub quads: Vec<Quad>,
    pub crops: Vec<RgbImage>,
    rx: f32,
    ry: f32,
    top: u32,
}
#[derive(Clone, Copy, Default)]
#[repr(C)]
struct Candidate {
    xy: [f32; 8],
    short_side: f32,
    score: f64,
}

unsafe extern "C" {
    fn aa_candidates(
        values: *const f32,
        w: i32,
        h: i32,
        threshold: f32,
        out: *mut Candidate,
        capacity: i32,
    ) -> i32;
    fn aa_min_rect(points: *const i32, len: i32, output: *mut f32, edge: *mut f32) -> bool;
    fn aa_rectify(
        src: *const u8,
        w: i32,
        h: i32,
        points: *const f32,
        dst: *mut u8,
        dw: i32,
        dh: i32,
    ) -> bool;
}

fn ordered(mut p: Quad, equal_swaps: bool) -> Quad {
    p.sort_by(|a, b| a[0].total_cmp(&b[0]));
    let swap = |a: f32, b: f32| if equal_swaps { a >= b } else { a > b };
    if swap(p[0][1], p[1][1]) {
        p.swap(0, 1);
    }
    if swap(p[2][1], p[3][1]) {
        p.swap(2, 3);
    }
    [p[0], p[2], p[3], p[1]]
}

fn qfrom(v: [f32; 8]) -> Quad {
    std::array::from_fn(|i| [v[2 * i], v[2 * i + 1]])
}
fn norm(a: [f32; 2], b: [f32; 2]) -> f32 {
    let (x, y) = (a[0] - b[0], a[1] - b[1]);
    (x * x + y * y).sqrt()
}

fn expand(points: Quad, ratio: f64) -> PhotoResult<Option<Quad>> {
    let mut double_area = 0.0;
    let mut perimeter = 0.0;
    let mut path = Vec::with_capacity(4);
    for n in 0..4 {
        let p = points[n].map(f64::from);
        let q = points[(n + 1) % 4].map(f64::from);
        double_area += p[0] * q[1] - p[1] * q[0];
        perimeter += (p[0] - q[0]).hypot(p[1] - q[1]);
        path.push(Coord {
            x: p[0] as i64,
            y: p[1] as i64,
        });
    }
    if perimeter == 0.0 {
        return Ok(None);
    }
    let polygon = Polygon::new(LineString(path), vec![]);
    let expanded = polygon.offset(
        double_area.abs() * 0.5 * ratio / perimeter,
        JoinType::Round(0.25),
        EndType::ClosedPolygon,
    );
    let coords: Vec<[i32; 2]> = expanded
        .0
        .iter()
        .flat_map(|p| p.exterior().0.iter().map(|p| [p.x as i32, p.y as i32]))
        .collect();
    if coords.is_empty() {
        return Ok(None);
    }
    let mut box_xy = [0.0; 8];
    let mut edge = 0.0;
    // SAFETY: input comprises len pairs of i32; output is eight f32 values.
    if !unsafe {
        aa_min_rect(
            coords.as_ptr().cast(),
            coords.len().try_into()?,
            box_xy.as_mut_ptr(),
            &mut edge,
        )
    } {
        return Err("OpenCV rectangle fit failed".into());
    }
    Ok((edge >= 5.0).then(|| ordered(qfrom(box_xy), true)))
}

fn rectified(image: &RgbImage, q: Quad) -> PhotoResult<RgbImage> {
    let w = norm(q[0], q[1]).max(norm(q[2], q[3])) as u32;
    let h = norm(q[0], q[3]).max(norm(q[1], q[2])) as u32;
    let mut out = RgbImage::new(w, h);
    // SAFETY: input and output are distinct packed RGB images and q contains four x/y pairs.
    if !unsafe {
        aa_rectify(
            image.as_ptr(),
            image.width().try_into()?,
            image.height().try_into()?,
            q.as_ptr().cast(),
            out.as_mut_ptr(),
            w.try_into()?,
            h.try_into()?,
        )
    } {
        return Err("OpenCV region crop failed".into());
    }
    Ok(if f64::from(h) >= 1.5 * f64::from(w) {
        imageops::rotate270(&out)
    } else {
        out
    })
}

fn pad_right(image: &RgbImage) -> RgbImage {
    let (w, h) = image.dimensions();
    if h <= 8 * w {
        return image.clone();
    }
    let mut last = [0; 3];
    for c in 0..3 {
        let mut edge: Vec<_> = (0..h).map(|y| image.get_pixel(w - 1, y)[c]).collect();
        edge.sort_unstable();
        last[c] =
            ((u16::from(edge[(edge.len() - 1) / 2]) + u16::from(edge[edge.len() / 2])) / 2) as u8;
    }
    let mut out = RgbImage::from_pixel(h.div_ceil(8), h, Rgb(last));
    imageops::replace(&mut out, image, 0, 0);
    out
}

fn padded_page(image: &RgbImage) -> PhotoResult<(RgbImage, f32, f32, u32)> {
    let mut p = pad_right(image);
    let (mut rx, mut ry) = (1.0, 1.0);
    for upper in [true, false] {
        let (w, h) = p.dimensions();
        let scale = if upper && w.max(h) > 2000 {
            2000.0 / f64::from(w.max(h))
        } else if !upper && w.min(h) < 30 {
            30.0 / f64::from(w.min(h))
        } else {
            continue;
        };
        let dw = dimension(w, scale);
        let dh = dimension(h, scale);
        p = resize_rgb(&p, dw, dh)?;
        rx = (f64::from(w) / dw as f64) as f32;
        ry = (f64::from(h) / dh as f64) as f32;
    }
    let (w, h) = p.dimensions();
    let top = if h <= 30 || f64::from(w) / f64::from(h) > 8.0 {
        (2 * (w / 8).max(30)).abs_diff(h) / 2
    } else {
        0
    };
    if top > 0 {
        let mut block = RgbImage::new(w, h + top * 2);
        imageops::replace(&mut block, &p, 0, i64::from(top));
        p = block;
    }
    Ok((p, rx, ry, top))
}

fn dimension(size: u32, ratio: f64) -> usize {
    (((f64::from(size) * ratio).trunc() / 32.0).round_ties_even() * 32.0) as usize
}

#[derive(PartialEq)]
struct Key(u32, u32, [u8; 16], bool, bool);
pub struct PageOcr {
    detector: Session,
    recognizer: Recognizer,
    use_cls: bool,
    cache: VecDeque<(Key, Vec<Row>)>,
}
impl PageOcr {
    pub fn open(runtime: &Path, models: &Path) -> PhotoResult<Self> {
        let env = environment(runtime)?;
        Ok(Self {
            detector: native_session(&env, &models.join("PP-OCRv6_det_small.onnx"))?,
            recognizer: Recognizer::with_environment(&env, models)?,
            use_cls: true,
            cache: VecDeque::new(),
        })
    }

    fn detect(&mut self, image: &RgbImage, tight: bool) -> PhotoResult<Vec<Quad>> {
        let (w, h) = image.dimensions();
        let scale = (736.0 / f64::from(w.min(h))).max(1.0);
        let (dw, dh) = (dimension(w, scale), dimension(h, scale));
        let resized = resize_rgb(image, dw, dh)?;
        let pixels = dw * dh;
        let mut input = vec![0.0; 3 * pixels];
        for (i, p) in resized.pixels().enumerate() {
            for c in 0..3 {
                input[c * pixels + i] =
                    ((f64::from(f32::from(p[c]) * (1f32 / 255.0)) - 0.5) / 0.5) as f32;
            }
        }
        let tensor = Tensor::from_array(([1, 3, dh, dw], input))?;
        let out = self.detector.run(ort::inputs![tensor])?;
        let (shape, scores) = out[0].try_extract_tensor::<f32>()?;
        if shape.len() != 4 || shape[0] != 1 || shape[1] != 1 {
            return Err("unexpected detector output".into());
        }
        let (mw, mh) = (i32::try_from(shape[3])?, i32::try_from(shape[2])?);
        let mut raw = vec![Candidate::default(); 1000];
        // SAFETY: output has capacity for 1000 Candidate values and scores contains a full 1x1xHxW tensor.
        let count = unsafe { aa_candidates(scores.as_ptr(), mw, mh, 0.3, raw.as_mut_ptr(), 1000) };
        if count < 0 {
            return Err("OpenCV contours failed".into());
        }
        let mut boxes = Vec::new();
        for candidate in &raw[..count as usize] {
            if candidate.short_side < 3.0 || candidate.score < if tight { 0.25 } else { 0.5 } {
                continue;
            }
            let Some(mut quad) = expand(
                ordered(qfrom(candidate.xy), true),
                if tight { 0.45 } else { 1.6 },
            )?
            else {
                continue;
            };
            for p in &mut quad {
                p[0] = (p[0] / mw as f32 * w as f32)
                    .round_ties_even()
                    .clamp(0.0, w as f32);
                p[1] = (p[1] / mh as f32 * h as f32)
                    .round_ties_even()
                    .clamp(0.0, h as f32);
            }
            let mut q = ordered(quad, false);
            for p in &mut q {
                p[0] = p[0].min((w - 1) as f32);
                p[1] = p[1].min((h - 1) as f32);
            }
            if norm(q[0], q[1]) as i32 > 3 && norm(q[0], q[3]) as i32 > 3 {
                boxes.push(q);
            }
        }
        boxes.sort_by(|a, b| a[0][1].total_cmp(&b[0][1]));
        let mut start = 0;
        for i in 1..=boxes.len() {
            if i == boxes.len() || boxes[i][0][1] - boxes[i - 1][0][1] >= 10.0 {
                boxes[start..i].sort_by(|a, b| a[0][0].total_cmp(&b[0][0]));
                start = i;
            }
        }
        Ok(boxes)
    }

    pub fn regions(&mut self, image: &RgbImage, tight: bool) -> PhotoResult<Regions> {
        if image.is_empty() {
            return Err("empty OCR image".into());
        }
        let (page, rx, ry, top) = padded_page(image)?;
        let quads = self.detect(&page, tight)?;
        let crops = quads
            .iter()
            .map(|&q| rectified(&page, q))
            .collect::<PhotoResult<Vec<_>>>()?;
        Ok(Regions {
            quads,
            crops,
            rx,
            ry,
            top,
        })
    }

    fn read_rows(&mut self, image: &RgbImage, tight: bool) -> PhotoResult<Vec<Row>> {
        let Regions {
            quads,
            mut crops,
            rx,
            ry,
            top,
        } = self.regions(image, tight)?;
        let readings = self.recognizer.recognize(&mut crops, self.use_cls)?;
        let mut result = Vec::new();
        for (q, (text, conf)) in quads.into_iter().zip(readings) {
            if text.trim().is_empty() || conf < 0.5 {
                continue;
            }
            let x = q.map(|p| (p[0] * rx).clamp(0.0, (image.width() - 1) as f32) as i32);
            let y = q.map(|p| ((p[1] - top as f32) * ry).clamp(0.0, image.height() as f32) as i32);
            result.push((
                [
                    *x.iter().min().unwrap(),
                    *y.iter().min().unwrap(),
                    *x.iter().max().unwrap(),
                    *y.iter().max().unwrap(),
                ],
                text,
                conf,
            ));
        }
        Ok(result)
    }

    pub(crate) fn isolated_text(&mut self, image: RgbImage) -> PhotoResult<Option<String>> {
        let mut crops = [image];
        let readings = self.recognizer.recognize(&mut crops, false)?;
        Ok(readings
            .into_iter()
            .next()
            .filter(|(_, confidence)| *confidence >= 0.60)
            .map(|(text, _)| text))
    }

    pub fn rows(&mut self, image: &RgbImage, upright: bool, tight: bool) -> PhotoResult<Vec<Row>> {
        let key = Key(
            image.width(),
            image.height(),
            Blake2b::<U16>::digest(image.as_raw()).into(),
            upright,
            tight,
        );
        if let Some(i) = self.cache.iter().position(|(k, _)| *k == key) {
            let entry = self.cache.remove(i).unwrap();
            let rows = entry.1.clone();
            self.cache.push_back(entry);
            return Ok(rows);
        }
        let previous = self.use_cls;
        if upright {
            self.use_cls = false;
        }
        let result = self.read_rows(image, tight).or_else(|_| {
            std::thread::sleep(std::time::Duration::from_secs(1));
            self.read_rows(image, tight)
        });
        if tight {
            self.use_cls = previous;
        }
        let rows = result?;
        if self.cache.len() >= 256 {
            self.cache.pop_front();
        }
        self.cache.push_back((key, rows.clone()));
        Ok(rows)
    }

    pub fn upright(&mut self, image: &RgbImage) -> PhotoResult<(u16, RgbImage)> {
        fn turn(p: &RgbImage, angle: u16) -> RgbImage {
            match angle {
                90 => imageops::rotate270(p),
                270 => imageops::rotate90(p),
                180 => imageops::rotate180(p),
                _ => p.clone(),
            }
        }
        let small = crate::photos::thumbnail(image, 1000);
        let (mut selected, mut best) = (0, 0);
        for angle in [0, 90, 270, 180] {
            let score: usize = self
                .rows(&turn(&small, angle), true, false)?
                .iter()
                .filter(|(b, _, s)| *s > 0.8 && b[2] - b[0] >= b[3] - b[1])
                .map(|(_, t, _)| t.chars().count())
                .sum();
            if score > best {
                selected = angle;
                best = score;
            }
        }
        Ok((selected, turn(image, selected)))
    }
}
