use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader, RgbImage};
use std::error::Error;
use std::io::{self, Cursor};
use std::path::Path;

pub type PhotoResult<T> = Result<T, Box<dyn Error + Send + Sync>>;

pub fn decode(bytes: &[u8]) -> PhotoResult<RgbImage> {
    let reader = ImageReader::new(Cursor::new(bytes)).with_guessed_format()?;
    let jpeg = reader.format() == Some(ImageFormat::Jpeg);
    let mut decoder = reader.into_decoder()?;
    let orientation = decoder.orientation()?;
    let mut image = if jpeg {
        // The baseline uses libjpeg-turbo's accurate IDCT and chroma upsampling.
        use turbojpeg::{Colorspace, PixelFormat, decompress, read_header};
        let cmyk = matches!(
            read_header(bytes)?.colorspace,
            Colorspace::CMYK | Colorspace::YCCK
        );
        let jpeg = decompress(
            bytes,
            if cmyk {
                PixelFormat::CMYK
            } else {
                PixelFormat::RGB
            },
        )?;
        let rgb = if cmyk {
            jpeg.pixels
                .chunks_exact(4)
                .flat_map(|p| {
                    [0, 1, 2].map(|i| ((u16::from(p[i]) * u16::from(p[3]) + 127) / 255) as u8)
                })
                .collect()
        } else {
            jpeg.pixels
        };
        let image = RgbImage::from_raw(jpeg.width.try_into()?, jpeg.height.try_into()?, rgb)
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid JPEG dimensions"))?;
        DynamicImage::ImageRgb8(image)
    } else {
        DynamicImage::from_decoder(decoder)?
    };
    image.apply_orientation(orientation);
    Ok(image.into_rgb8())
}

pub fn load(path: &Path) -> PhotoResult<RgbImage> {
    decode(&std::fs::read(path)?)
}

// Pillow's default non-paletted resize is separable bicubic, rounded to
// eight-bit channels after each pass. Downsampling widens the kernel.
fn cubic(x: f64) -> f64 {
    let x = x.abs();
    if x < 1.0 {
        ((1.5 * x - 2.5) * x) * x + 1.0
    } else if x < 2.0 {
        (((x - 5.0) * x + 8.0) * x - 4.0) * -0.5
    } else {
        0.0
    }
}

struct Kernel {
    first: usize,
    weights: Vec<i32>,
}

fn kernels(input: usize, extent: f64, output: usize) -> Vec<Kernel> {
    let scale = extent / output as f64;
    let window = scale.max(1.0);
    (0..output)
        .map(|x| {
            let center = (x as f64 + 0.5) * scale;
            let first = (center - 2.0 * window + 0.5).max(0.0) as usize;
            let end = ((center + 2.0 * window + 0.5) as usize).min(input);
            let mut weights: Vec<_> = (first..end)
                .map(|i| cubic((i as f64 - center + 0.5) / window))
                .collect();
            let sum: f64 = weights.iter().sum();
            if sum != 0.0 {
                for w in &mut weights {
                    *w /= sum;
                }
            }
            Kernel {
                first,
                weights: weights
                    .into_iter()
                    .map(|w| (w * 4194304.0).round() as i32)
                    .collect(),
            }
        })
        .collect()
}

fn filtered(data: &[u8], first: usize, stride: usize, weights: &[i32]) -> u8 {
    let mut sum = 1i64 << 21;
    for (i, weight) in weights.iter().enumerate() {
        sum += i64::from(data[first + i * stride]) * i64::from(*weight);
    }
    (sum >> 22).clamp(0, 255) as u8
}

pub fn resize_pixels(
    data: &[u8],
    w: usize,
    h: usize,
    channels: usize,
    dw: usize,
    dh: usize,
) -> Vec<u8> {
    resize_box(data, w, h, channels, dw, dh, w as f64, h as f64)
}

fn resize_box(
    data: &[u8],
    w: usize,
    h: usize,
    channels: usize,
    dw: usize,
    dh: usize,
    extent_x: f64,
    extent_y: f64,
) -> Vec<u8> {
    let horizontal = if w != dw || extent_x != dw as f64 {
        let kernels = kernels(w, extent_x, dw);
        let mut output = vec![0; dw * h * channels];
        for y in 0..h {
            for (x, kernel) in kernels.iter().enumerate() {
                for c in 0..channels {
                    output[(y * dw + x) * channels + c] = filtered(
                        data,
                        (y * w + kernel.first) * channels + c,
                        channels,
                        &kernel.weights,
                    );
                }
            }
        }
        output
    } else {
        data.to_vec()
    };
    if h == dh && extent_y == dh as f64 {
        return horizontal;
    }
    let mut output = vec![0; dw * dh * channels];
    let stride = dw * channels;
    for (y, kernel) in kernels(h, extent_y, dh).iter().enumerate() {
        for x in 0..stride {
            output[y * stride + x] = filtered(
                &horizontal,
                kernel.first * stride + x,
                stride,
                &kernel.weights,
            );
        }
    }
    output
}

/// Resize the already decoded, orientation-corrected RGB photo the way Pillow's
/// thumbnail does for a copy of the image. It may reduce integer blocks first.
pub fn thumbnail(image: &RgbImage, side: u32) -> RgbImage {
    assert!(side > 0);
    let (w, h) = image.dimensions();
    if w <= side && h <= side {
        return image.clone();
    }
    let ratio = f64::from(w) / f64::from(h);
    let nearest = |n: f64, scale: &dyn Fn(f64) -> f64| {
        let lo = n.floor();
        let hi = n.ceil();
        if scale(lo) <= scale(hi) {
            lo.max(1.0) as u32
        } else {
            hi.max(1.0) as u32
        }
    };
    let (dw, dh) = if ratio <= 1.0 {
        (
            nearest(f64::from(side) * ratio, &|x| {
                (ratio - x / f64::from(side)).abs()
            }),
            side,
        )
    } else {
        (
            side,
            nearest(f64::from(side) / ratio, &|y| {
                if y == 0.0 {
                    0.0
                } else {
                    (ratio - f64::from(side) / y).abs()
                }
            }),
        )
    };
    let (fx, fy) = ((w / dw / 2).max(1), (h / dh / 2).max(1));
    if fx == 1 && fy == 1 {
        return RgbImage::from_raw(
            dw,
            dh,
            resize_pixels(
                image.as_raw(),
                w as usize,
                h as usize,
                3,
                dw as usize,
                dh as usize,
            ),
        )
        .unwrap();
    }
    let (rw, rh) = (w.div_ceil(fx), h.div_ceil(fy));
    let reduced = RgbImage::from_fn(rw, rh, |x, y| {
        let (x0, y0) = (x * fx, y * fy);
        let (x1, y1) = ((x0 + fx).min(w), (y0 + fy).min(h));
        let n = (x1 - x0) * (y1 - y0);
        let mut sum = [0u32; 3];
        for yy in y0..y1 {
            for xx in x0..x1 {
                let p = image.get_pixel(xx, yy);
                for i in 0..3 {
                    sum[i] += u32::from(p[i]);
                }
            }
        }
        image::Rgb(sum.map(|s| ((s + n / 2) / n) as u8))
    });
    let resized = resize_box(
        reduced.as_raw(),
        rw as usize,
        rh as usize,
        3,
        dw as usize,
        dh as usize,
        f64::from(w as f32 / fx as f32),
        f64::from(h as f32 / fy as f32),
    );
    RgbImage::from_raw(dw, dh, resized).unwrap()
}

fn mean(values: &[f32]) -> f32 {
    fn sum(v: &[f32]) -> f32 {
        match v.len() {
            0..8 => v.iter().fold(-0.0, |acc, item| acc + item),
            8..=128 => {
                let mut accum: [f32; 8] = v[..8].try_into().unwrap();
                let mut chunks = v[8..].chunks_exact(8);
                for chunk in &mut chunks {
                    for i in 0..8 {
                        accum[i] += chunk[i];
                    }
                }
                let [a, b, c, d, e, f, g, h] = accum;
                chunks
                    .remainder()
                    .iter()
                    .fold(((a + b) + (c + d)) + ((e + f) + (g + h)), |n, x| n + x)
            }
            _ => {
                let mid = (v.len() / 2) & !7;
                sum(&v[..mid]) + sum(&v[mid..])
            }
        }
    }
    sum(values) / values.len() as f32
}

pub fn signature(image: &RgbImage, size: (usize, usize)) -> Vec<f32> {
    let gray: Vec<_> = image
        .pixels()
        .map(|p| {
            ((19595 * u32::from(p[0]) + 38470 * u32::from(p[1]) + 7471 * u32::from(p[2]) + 32768)
                >> 16) as u8
        })
        .collect();
    let mut values: Vec<_> = resize_pixels(
        &gray,
        image.width() as usize,
        image.height() as usize,
        1,
        size.0,
        size.1,
    )
    .into_iter()
    .map(f32::from)
    .collect();
    let avg = mean(&values);
    for v in &mut values {
        *v -= avg;
    }
    let squared: Vec<_> = values.iter().map(|v| v * v).collect();
    let scale = mean(&squared).sqrt() + 0.001;
    for v in &mut values {
        *v /= scale;
    }
    values
}

pub(crate) fn distance(a: &[f32], b: &[f32]) -> f32 {
    mean(
        &a.iter()
            .zip(b)
            .map(|(x, y)| (x - y).abs())
            .collect::<Vec<_>>(),
    )
}

pub(crate) fn aspect(image: &RgbImage) -> f64 {
    f64::from(image.width()) / f64::from(image.height().max(1))
}

pub fn same_picture(image: &RgbImage, thumb: &RgbImage) -> bool {
    let ratio = aspect(thumb);
    if (aspect(image) - ratio).abs() > 0.08 * ratio {
        return false;
    }
    distance(&signature(image, (24, 32)), &signature(thumb, (24, 32))) <= 0.45
}
