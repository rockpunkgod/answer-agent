use super::*;
use crate::mark_geometry::percentile;
fn median(v: &mut [f64]) -> f64 {
    percentile(v, 0.5)
}
fn scan(
    mask: &GrayImage,
    [x, y, r, b]: BoxRect,
) -> Option<(Vec<Vec<i32>>, [std::ops::Range<usize>; 8])> {
    let mut lines: Vec<_> = (y..b)
        .map(|yy| {
            (x..r)
                .filter(|xx| mask.get_pixel(*xx as u32, yy as u32)[0] != 0)
                .map(|xx| xx - x)
                .collect::<Vec<_>>()
        })
        .collect();
    let first = lines.iter().position(|v| !v.is_empty())?;
    let last = lines.iter().rposition(|v| !v.is_empty())?;
    lines.truncate(last + 1);
    let lines = lines.split_off(first);
    let n = lines.len();
    if n < 8 {
        return None;
    }
    let start = |i: usize| i * (n / 8) + i.min(n % 8);
    Some((lines, std::array::from_fn(|i| start(i)..start(i + 1))))
}
pub fn open_arc(mask: &GrayImage, b: BoxRect) -> Option<f64> {
    let (lines, bands) = scan(mask, b)?;
    let mut edges = Vec::new();
    for band in &bands {
        let mut xs: Vec<_> = lines[band.clone()]
            .iter()
            .flatten()
            .map(|&x| f64::from(x))
            .collect();
        if xs.is_empty() {
            return None;
        }
        edges.push([
            percentile(&mut xs, 0.1),
            percentile(&mut xs, 0.5),
            percentile(&mut xs, 0.9),
        ]);
    }
    let top = edges[0];
    let middle = edges[3];
    if top[0] <= middle[2] || !edges[..4].windows(2).all(|w| w[0][1] > w[1][1]) {
        return None;
    }
    let stroke = median(&mut edges[1..4].iter().map(|s| s[2] - s[0]).collect::<Vec<_>>());
    let (x, y) = (bands[4].start..bands[6].end)
        .filter_map(|i| {
            let xs = &lines[i];
            xs.windows(2)
                .any(|w| f64::from(w[1] - w[0]) > stroke)
                .then(|| (*xs.last().unwrap(), i))
        })
        .max()?;
    if f64::from(x) <= top[2] || !edges[4..7].iter().any(|s| s[0] < middle[0]) {
        return None;
    }
    Some(
        (f64::from(x) - top[1])
            .atan2(y as f64 - (bands[0].end - 1) as f64 / 2.)
            .to_degrees(),
    )
}
pub fn single_bowl(mask: &GrayImage, b: BoxRect) -> bool {
    let Some((lines, bands)) = scan(mask, b) else {
        return false;
    };
    if lines.iter().filter(|v| !v.is_empty()).count() < 8 {
        return false;
    }
    let mut left = 0;
    let mut right = i32::MAX;
    for xs in &lines[bands[2].start..bands[5].end] {
        let Some(split) = xs
            .windows(2)
            .reduce(|a, b| if a[1] - a[0] >= b[1] - b[0] { a } else { b })
        else {
            return false;
        };
        if split[1] - split[0] <= (split[0] - xs[0]).max(xs.last().unwrap() - split[1]).max(1) {
            return false;
        }
        left = left.max(split[0] + 1);
        right = right.min(split[1]);
    }
    let mid = (left + right) / 2;
    if left >= right || !lines[bands[0].clone()].iter().any(|v| v.contains(&mid)) {
        return false;
    }
    lines[bands[7].clone()].iter().any(|xs| {
        xs.len() > 1
            && xs[0] < left
            && *xs.last().unwrap() < (right + b[2] - b[0]) / 2
            && *xs.last().unwrap() > mid
            && xs.windows(2).any(|s| s[1] - s[0] > 1)
    })
}
pub fn views(image: &RgbImage, [x, y, r, b]: BoxRect) -> (RgbImage, RgbImage, GrayImage) {
    let (w, h) = (r - x, b - y);
    let photo = crop(
        image,
        [
            (x - w / 2).max(0),
            (y - h / 3).max(0),
            (r + w / 2).min(image.width() as i32),
            (b + h / 3).min(image.height() as i32),
        ],
    );
    let paper: [f32; 3] = std::array::from_fn(|k| {
        median(&mut photo.pixels().map(|p| f64::from(p[k])).collect::<Vec<_>>()).max(1.) as f32
    });
    let mut red = Vec::new();
    let mut edge = Vec::new();
    for (x, _, p) in photo.enumerate_pixels() {
        let n = f32::from(p[0]) / paper[0]
            - (f32::from(p[1]) / paper[1]).max(f32::from(p[2]) / paper[2]);
        let n = f64::from(n.max(0.));
        red.push(n);
        if x < ((w / 5).max(1) as u32) {
            edge.push(n);
        }
    }
    let small = |samples: &mut [f64], q: f64| {
        samples.sort_unstable_by(f64::total_cmp);
        // Numpy interpolates the percentile of a float32 array in the input dtype.
        let k = (samples.len() - 1) as f64 * q;
        let a = samples[k.floor() as usize] as f32;
        let b = samples[k.ceil() as usize] as f32;
        if k.fract() >= 0.5 {
            b - (b - a) * (1. - k.fract()) as f32
        } else {
            a + (b - a) * k.fract() as f32
        }
    };
    let lo = small(&mut edge, 0.95);
    let hi = small(&mut red.clone(), 0.995);
    let mut enhanced = RgbImage::new(photo.width(), photo.height());
    let mut isolated = GrayImage::new(photo.width(), photo.height());
    for ((p, c), (&s, g)) in photo
        .pixels()
        .zip(enhanced.pixels_mut())
        .zip(red.iter().zip(isolated.pixels_mut()))
    {
        let strength = ((s as f32 - lo) / (hi - lo).max(0.01)).clamp(0., 1.);
        let base =
            (185. + f64::from(crate::ink::grayscale(p)) / 255. * 70.) * f64::from(1. - strength);
        *c = Rgb([185., 15., 33.].map(|v| (base + f64::from(v * strength)) as u8));
        *g = image::Luma([((1. - strength) * 255.) as u8]);
    }
    (photo, enhanced, isolated)
}
fn rotate(im: &RgbImage, degrees: f64) -> RgbImage {
    let (w, h) = (f64::from(im.width()), f64::from(im.height()));
    let theta = -degrees.rem_euclid(360.).to_radians();
    let fixed = |v: f64| (v * 1e15).round_ties_even() / 1e15;
    let (a, b) = (fixed(theta.cos()), fixed(theta.sin()));
    let map = |x: f64, y: f64| (a * x + b * y, -b * x + a * y);
    let (mut tx, mut ty) = map(-w / 2., -h / 2.);
    tx += w / 2.;
    ty += h / 2.;
    let corners = [(0., 0.), (w, 0.), (w, h), (0., h)].map(|(x, y)| {
        let (x, y) = map(x, y);
        (x + tx, y + ty)
    });
    let span = |axis: usize| {
        let v = corners.map(|p| if axis == 0 { p.0 } else { p.1 });
        v.into_iter().fold(f64::NEG_INFINITY, f64::max).ceil()
            - v.into_iter().fold(f64::INFINITY, f64::min).floor()
    };
    let (nw, nh) = (span(0), span(1));
    let (dx, dy) = map(-(nw - w) / 2., -(nh - h) / 2.);
    tx += dx;
    ty += dy;
    let cubic = |[a, b, c, d]: [f64; 4], t: f64| {
        b + t * ((c - a) + t * (2. * (a - b) + c - d + t * (-a + b - c + d)))
    };
    RgbImage::from_fn(nw as u32, nh as u32, |x, y| {
        let (x, y) = map(f64::from(x) + 0.5, f64::from(y) + 0.5);
        let (x, y) = (x + tx, y + ty);
        if x < 0. || x >= w || y < 0. || y >= h {
            return Rgb([255; 3]);
        }
        let (x, y) = (x - 0.5, y - 0.5);
        let (ix, iy) = (x.floor() as i32, y.floor() as i32);
        Rgb(std::array::from_fn(|k| {
            let rows = std::array::from_fn(|j| {
                let yy = (iy + j as i32 - 1).clamp(0, im.height() as i32 - 1) as u32;
                let line = std::array::from_fn(|i| {
                    f64::from(
                        im.get_pixel(
                            (ix + i as i32 - 1).clamp(0, im.width() as i32 - 1) as u32,
                            yy,
                        )[k],
                    )
                });
                cubic(line, x - ix as f64)
            });
            cubic(rows, y - iy as f64).clamp(0., 255.) as u8
        }))
    })
}
const PROMPT: &str = "这是一名学生真实英语选择题的手写批改特写。只辨认中央那整个较大的红笔或深色字形，不读背景印刷文字。先描述笔画和开口方向，然后判断它最像哪个选项字母（A、B、C、D），或是勾、叉、斜线，不能辨认填问号。注意某些学生写字母时笔画没有完全接拢。输出 JSON {\"shape\":\"一句话\",\"symbol\":\"一个字母或勾或叉或?\",\"alternative\":\"次可能的字形\"}";
fn url_rgb(image: &RgbImage, size: u32) -> PhotoResult<String> {
    grade_inputs::url(
        image,
        92,
        (size as f64 / f64::from(image.width().max(image.height()))).max(1.),
    )
}
fn url_gray(image: &GrayImage, size: u32) -> PhotoResult<String> {
    let (w, h) = image.dimensions();
    let scale = (size as f64 / f64::from(w.max(h))).max(1.);
    if scale == 1. {
        return crate::reading_frame::gray_url(image);
    }
    let (nw, nh) = ((w as f64 * scale) as u32, (h as f64 * scale) as u32);
    let pix = photos::resize_pixels(
        image.as_raw(),
        w as usize,
        h as usize,
        1,
        nw as usize,
        nh as usize,
    );
    crate::reading_frame::gray_url(&GrayImage::from_raw(nw, nh, pix).ok_or("分色图尺寸无效")?)
}
pub fn read(
    image: &RgbImage,
    mask: &GrayImage,
    r: &Region,
    ask: &impl Fn(&str, &str) -> PhotoResult<Value>,
) -> PhotoResult<Value> {
    let (original, colour, isolated) = views(image, r.b);
    let angle = open_arc(mask, r.b);
    let physical = if angle.is_some() {
        "C"
    } else if single_bowl(mask, r.b) {
        "D"
    } else {
        ""
    };
    let get = |prompt: &str, url: String| -> PhotoResult<String> {
        let v = ask(prompt, &url)?;
        Ok(v["symbol"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or("?")
            .trim()
            .to_uppercase())
    };
    let mut seen = vec![
        get(PROMPT, url_rgb(&original, 450)?)?,
        get(PROMPT, url_rgb(&colour, 450)?)?,
    ];
    if seen[0] != seen[1] || !physical.is_empty() && seen[0] != physical {
        let url = if let Some(a) = angle {
            url_rgb(&rotate(&colour, -a), 450)?
        } else {
            url_gray(&isolated, 450)?
        };
        seen.push(get(PROMPT, url)?);
    }
    let count = |seen: &[String], s: &str| seen.iter().filter(|v| *v == s).count();
    if !physical.is_empty() && count(&seen, physical) < 2 {
        let row = crop(image, r.context);
        let (w, h) = colour.dimensions();
        let (nw, nh) = (w * 2, h * 2);
        let large = RgbImage::from_raw(
            nw,
            nh,
            photos::resize_pixels(
                colour.as_raw(),
                w as usize,
                h as usize,
                3,
                nw as usize,
                nh as usize,
            ),
        )
        .ok_or("红笔放大图尺寸无效")?;
        let mut panel =
            RgbImage::from_pixel(row.width() + nw + 12, row.height().max(nh), Rgb([255; 3]));
        image::imageops::replace(&mut panel, &row, 0, 0);
        image::imageops::replace(&mut panel, &large, i64::from(row.width() + 12), 0);
        seen.push(get(&format!("左边是印刷题号和手写原貌，右边放大了同一题另写的浅红色字形。区分黑笔原选与红笔，只判断右图中央的红笔。{PROMPT}"),url_rgb(&panel,900)?)?);
    }
    let letters = seen
        .iter()
        .map(String::as_str)
        .filter(|v| matches!(*v, "A" | "B" | "C" | "D"))
        .collect::<BTreeSet<_>>();
    let mut letter = if letters.len() == 1 {
        *letters.first().unwrap()
    } else {
        ""
    };
    if !physical.is_empty() {
        let rival = letters
            .iter()
            .copied()
            .filter(|&v| v != physical)
            .map(|v| count(&seen, v))
            .max()
            .unwrap_or(0);
        let support = count(&seen, physical);
        letter = if support > 0 && (rival < 2 || support > rival) {
            physical
        } else {
            ""
        };
    }
    if !letter.is_empty() && count(&seen, letter) < 2 && letter != physical {
        letter = "";
    }
    Ok(
        json!({"number":r.n.to_string(),"id":r.id,"views":seen,"open_arc":angle.is_some(),"single_bowl":physical=="D","letter":letter}),
    )
}
