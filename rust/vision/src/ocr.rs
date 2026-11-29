use crate::photos::{PhotoResult, aspect};
use image::RgbImage;
use ort::environment::Environment;
use ort::session::{Session, builder::GraphOptimizationLevel};
use ort::value::Tensor;
use std::io;
use std::path::Path;
use std::sync::Mutex;

/// The intake, grading and answer workers own separate sessions, but ONNX Runtime
/// permits only one environment in the process. Keep it alive across worker restarts.
pub(crate) fn environment(runtime: &Path) -> PhotoResult<Environment> {
    static PROCESS_ENV: Mutex<Option<Environment>> = Mutex::new(None);
    let mut shared = PROCESS_ENV.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    if let Some(env) = shared.as_ref() {
        return Ok(env.clone());
    }
    let env = ort::init_from(runtime)?
        .with_execution_providers([ort::ep::CPU::default().with_arena_allocator(false).build()])
        .build()?;
    *shared = Some(env.clone());
    Ok(env)
}

unsafe extern "C" {
    fn aa_batch_order(ratios: *mut f64, indices: *mut usize, len: usize) -> bool;
    fn aa_resize_rgb(
        source: *const u8,
        width: i32,
        height: i32,
        target: *mut u8,
        dw: i32,
        dh: i32,
    ) -> bool;
}

pub(crate) fn resize_rgb(src: &RgbImage, w: usize, h: usize) -> PhotoResult<RgbImage> {
    let (w, h) = (u32::try_from(w)?, u32::try_from(h)?);
    if w == 0 || h == 0 || src.is_empty() {
        return Err("empty resize".into());
    }
    let mut out = RgbImage::new(w, h);
    // SAFETY: dimensions come from the corresponding three-channel buffers. Both
    // borrows outlive the synchronous call and the C++ wrapper catches exceptions.
    let ok = unsafe {
        aa_resize_rgb(
            src.as_ptr(),
            src.width().try_into()?,
            src.height().try_into()?,
            out.as_mut_ptr(),
            w.try_into()?,
            h.try_into()?,
        )
    };
    if !ok {
        return Err(io::Error::other("OpenCV could not resize image").into());
    }
    Ok(out)
}

pub(crate) fn native_session(env: &Environment, path: &Path) -> PhotoResult<Session> {
    Ok(Session::builder(env)?
        .with_intra_threads(4)
        .map_err(|e| io::Error::other(e.to_string()))?
        .with_inter_threads(1)
        .map_err(|e| io::Error::other(e.to_string()))?
        .with_optimization_level(GraphOptimizationLevel::All)
        .map_err(|e| io::Error::other(e.to_string()))?
        .commit_from_file(path)?)
}

fn normalized(crops: &[RgbImage], ids: &[usize], width: usize) -> PhotoResult<Vec<f32>> {
    let mut output = vec![0.0; ids.len() * 3 * 48 * width];
    for (n, &idx) in ids.iter().enumerate() {
        let w = ((48.0 * aspect(&crops[idx])).ceil() as usize).min(width);
        let image = resize_rgb(&crops[idx], w, 48)?;
        for (x, y, p) in image.enumerate_pixels() {
            for c in 0..3 {
                output[((n * 3 + c) * 48 + y as usize) * width + x as usize] =
                    (f32::from(p[c]) / 255.0 - 0.5) / 0.5;
            }
        }
    }
    Ok(output)
}

fn scalar_order(keys: &[f64], indices: &mut [usize]) {
    if indices.len() <= 16 {
        for pos in 1..indices.len() {
            let v = indices[pos];
            let mut i = pos;
            while i > 0 && keys[v] < keys[indices[i - 1]] {
                indices[i] = indices[i - 1];
                i -= 1;
            }
            indices[i] = v;
        }
        return;
    }
    let end = indices.len() - 1;
    let mid = end / 2;
    if keys[indices[mid]] < keys[indices[0]] {
        indices.swap(0, mid);
    }
    if keys[indices[end]] < keys[indices[mid]] {
        indices.swap(end, mid);
    }
    if keys[indices[mid]] < keys[indices[0]] {
        indices.swap(0, mid);
    }
    let pivot = keys[indices[mid]];
    indices.swap(mid, end - 1);
    let (mut i, mut j) = (0, end - 1);
    loop {
        i += 1;
        while keys[indices[i]] < pivot {
            i += 1;
        }
        j -= 1;
        while pivot < keys[indices[j]] {
            j -= 1;
        }
        if i >= j {
            break;
        }
        indices.swap(i, j);
    }
    indices.swap(i, end - 1);
    scalar_order(keys, &mut indices[..i]);
    scalar_order(keys, &mut indices[i + 1..]);
}

pub struct Recognizer {
    rec: Session,
    cls: Session,
    vocabulary: Vec<String>,
}

impl Recognizer {
    pub fn open(runtime: &Path, models: &Path) -> PhotoResult<Self> {
        let env = environment(runtime)?;
        Self::with_environment(&env, models)
    }

    pub(crate) fn with_environment(env: &Environment, models: &Path) -> PhotoResult<Self> {
        let rec = native_session(env, &models.join("PP-OCRv6_rec_small.onnx"))?;
        let cls = native_session(env, &models.join("ch_ppocr_mobile_v2.0_cls_mobile.onnx"))?;
        let chars = rec
            .metadata()?
            .custom("character")
            .ok_or("recognition dictionary missing")?;
        let mut vocabulary = vec![String::from("blank")];
        vocabulary.extend(chars.lines().map(str::to_owned));
        vocabulary.push(String::from(" "));
        Ok(Self {
            rec,
            cls,
            vocabulary,
        })
    }

    pub fn recognize(
        &mut self,
        crops: &mut [RgbImage],
        use_cls: bool,
    ) -> PhotoResult<Vec<(String, f64)>> {
        let mut indices: Vec<usize> = (0..crops.len()).collect();
        let mut ratios: Vec<_> = crops.iter().map(aspect).collect();
        if is_x86_feature_detected!("avx2") && !indices.is_empty() {
            // SAFETY: both arrays contain len elements, and AVX2 was checked at runtime.
            if !unsafe { aa_batch_order(ratios.as_mut_ptr(), indices.as_mut_ptr(), indices.len()) }
            {
                return Err("recognition batch sort failed".into());
            }
        } else {
            scalar_order(&ratios, &mut indices);
        }
        let mut results = vec![(String::new(), 0.0); crops.len()];
        for ids in indices.chunks(6) {
            if use_cls {
                let tensor =
                    Tensor::from_array(([ids.len(), 3, 48, 192], normalized(crops, ids, 192)?))?;
                let out = self.cls.run(ort::inputs![tensor])?;
                let (_shape, scores) = out[0].try_extract_tensor::<f32>()?;
                for (id, score) in ids.iter().zip(scores.chunks_exact(2)) {
                    if score[1] > score[0] && score[1] > 0.9 {
                        image::imageops::rotate180_in_place(&mut crops[*id]);
                    }
                }
            }
            let max_ratio = ids
                .iter()
                .map(|i| aspect(&crops[*i]))
                .fold(320.0 / 48.0, f64::max);
            let width = (48.0 * max_ratio) as usize;
            let tensor =
                Tensor::from_array(([ids.len(), 3, 48, width], normalized(crops, ids, width)?))?;
            let out = self.rec.run(ort::inputs![tensor])?;
            let (shape, scores) = out[0].try_extract_tensor::<f32>()?;
            if shape.len() != 3
                || shape[0] as usize != ids.len()
                || shape[2] as usize != self.vocabulary.len()
            {
                return Err(
                    io::Error::other(format!("unexpected recognition tensor {shape:?}")).into(),
                );
            }
            let chars = shape[2] as usize;
            for (id, logits) in ids
                .iter()
                .zip(scores.chunks_exact(chars * shape[1] as usize))
            {
                let mut text = String::new();
                let mut conf = Vec::new();
                let mut last = 0;
                for t in logits.chunks_exact(chars) {
                    let mut best = 0;
                    for (i, &value) in t.iter().enumerate().skip(1) {
                        if value > t[best] {
                            best = i;
                        }
                    }
                    if best != 0 && best != last {
                        text.push_str(&self.vocabulary[best]);
                        conf.push(format!("{:.5}", t[best]).parse::<f64>()?);
                    }
                    last = best;
                }
                let avg = if conf.is_empty() {
                    0.0
                } else {
                    conf.iter().sum::<f64>() / conf.len() as f64
                };
                results[*id] = (text, (avg * 100000.0).round_ties_even() / 100000.0);
            }
        }
        Ok(results)
    }
}
