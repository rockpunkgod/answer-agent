use super::*;
use crate::cursor::{
    chat::{ChatMessage, parse_chat},
    controls::{Layout, Rect},
    desktop::read_view,
    fingerprint::{hamming, similar, text_key},
    layout,
    navigation::content_shift,
};
use answer_vision::{detector::PageOcr, photos::resize_lanczos};
use image::{Rgb, RgbImage};
static OCR: LazyLock<Mutex<Option<PageOcr>>> = LazyLock::new(|| Mutex::new(None));
pub(super) fn diagnose(frame: &Pixels, layout_test: bool) -> Result<Value, ApiError> {
    let mut engine = OCR.lock().unwrap();
    if engine.is_none() {
        let (rt, models) = crate::service::ocr_files(&std::env::current_exe().map_err(bad)?);
        *engine = Some(PageOcr::open(&rt, &models).map_err(bad)?);
    }
    archived(frame, layout_test, engine.as_mut().unwrap())
}
fn parse(pix: &Pixels, ocr: &mut PageOcr) -> Result<(Layout, Vec<ChatMessage>), ApiError> {
    let l = layout::detect(pix).map_err(bad)?;
    let chat = parse_chat(pix, &l, ocr, None, 0).map_err(bad)?;
    Ok((l, chat.messages.into_iter().filter(|r| !r.cut).collect()))
}
fn alike(a: &ChatMessage, b: &ChatMessage) -> bool {
    if (a.side, a.kind, a.sender.is_empty()) != (b.side, b.kind, b.sender.is_empty()) {
        return false;
    }
    if a.kind == "image" {
        return hamming(&a.fingerprint, &b.fingerprint) <= 40;
    }
    let (x, y) = (text_key(&a.text), text_key(&b.text));
    x == y || (x.chars().count().min(y.chars().count()) >= 6 && similar(&x, &y) >= 0.8)
}
fn pixels(image: RgbImage) -> Pixels {
    Pixels {
        width: image.width() as usize,
        height: image.height() as usize,
        rgb: image.into_raw(),
        scale_x: 1.,
        scale_y: 1.,
    }
}
pub fn archived(p: &Pixels, layout_test: bool, ocr: &mut PageOcr) -> Result<Value, ApiError> {
    if !layout_test {
        let view = read_view(p, ocr).map_err(bad)?;
        let items = parse_chat(p, &view.layout, ocr, None, 0)
            .map_err(bad)?
            .messages;
        let messages=items.iter().skip(items.len().saturating_sub(8)).map(|m|json!({"side":m.side,"kind":m.kind,"sender":m.sender,"text":m.text.chars().take(80).collect::<String>()})).collect::<Vec<_>>();
        return Ok(
            json!({"ok":true,"title":view.title,"size":[p.width,p.height],"messages":messages}),
        );
    }
    let (l, base) = parse(p, ocr)?;
    let r = l.chat;
    let rows = (r.bottom - r.top) as u32;
    let original = RgbImage::from_raw(p.width as u32, p.height as u32, p.rgb.clone())
        .ok_or_else(|| bad("无效的窗口截图"))?;
    let mut checks = vec![];
    let mut compare = |label: String, other: Pixels, scale: f64, suffix: bool| {
        let (l2, other) = match parse(&other, ocr) {
            Ok(v) => v,
            Err(e) => {
                checks.push(
                    json!({"label":label,"ok":false,"detail":format!("识别失败：{}",e.message)}),
                );
                return;
            }
        };
        let moved = (f64::from(l2.chat.top) / scale - f64::from(r.top)).abs() > 3.;
        let compared = base.len().min(other.len());
        let wrong = base
            .iter()
            .rev()
            .zip(other.iter().rev())
            .filter(|(a, b)| !alike(a, b))
            .count();
        let missing = if suffix {
            0
        } else {
            base.len().saturating_sub(other.len())
        };
        checks.push(json!({"label":label,"ok":!moved&&wrong==0&&missing==0,"detail":format!("聊天区顶边 {:.0}，比对 {compared} 条，不一致 {wrong}，缺 {missing}",f64::from(l2.chat.top)/scale)}));
    };
    for scale in [0.8, 1.25, 1.5, 2.] {
        let w = (p.width as f64 * scale).round_ties_even() as usize;
        let h = (p.height as f64 * scale).round_ties_even() as usize;
        compare(
            format!("显示缩放 ×{scale:?}"),
            Pixels {
                width: w,
                height: h,
                rgb: resize_lanczos(&p.rgb, p.width, p.height, 3, w, h),
                scale_x: 1.,
                scale_y: 1.,
            },
            scale,
            false,
        );
    }
    for f in [0.75, 0.5, 0.35] {
        let keep = (f64::from(rows) * f) as u32;
        let start = r.bottom as u32 - keep;
        let h = r.top as u32 + p.height as u32 - start;
        let mut short = RgbImage::new(p.width as u32, h);
        let hi =
            image::imageops::crop_imm(&original, 0, 0, p.width as u32, r.top as u32).to_image();
        let low =
            image::imageops::crop_imm(&original, 0, start, p.width as u32, p.height as u32 - start)
                .to_image();
        image::imageops::replace(&mut short, &hi, 0, 0);
        image::imageops::replace(&mut short, &low, 0, i64::from(r.top));
        compare(
            format!("窗口高度 {}%", (100. * f) as i32),
            pixels(short),
            1.,
            true,
        )
    }
    let (mut total, mut wrong) = (0, 0);
    for h in [250, 400, 600] {
        for shift in [40, 120, h / 2, h + 30] {
            if r.top + shift + h > r.bottom {
                continue;
            }
            let rc = Rect {
                left: r.left,
                top: r.top,
                right: r.right,
                bottom: r.top + h,
            };
            let canvases = [r.top + shift, r.top].map(|start| {
                let mut out = RgbImage::from_pixel(
                    p.width as u32,
                    (r.top + h + 10) as u32,
                    Rgb(l.background),
                );
                let clip =
                    image::imageops::crop_imm(&original, 0, start as u32, p.width as u32, h as u32)
                        .to_image();
                image::imageops::replace(&mut out, &clip, 0, i64::from(r.top));
                out
            });
            let measured = content_shift(&canvases[0], rc, &canvases[1], rc);
            total += 1;
            if measured.is_some_and(|n| {
                n != if (shift as f64) < h as f64 * 0.85 {
                    shift
                } else {
                    -1
                }
            }) {
                wrong += 1;
            }
        }
    }
    checks.push(json!({"label":"翻页重叠测量","ok":wrong==0,"detail":format!("{}/{total} 次量对或不下结论",total-wrong)}));
    let per_notch = 108. * (f64::from(r.top) / 100.).clamp(1., 3.);
    let mut notes = vec![];
    if f64::from(rows) < per_notch * 5. / 0.8 {
        notes.push(format!(
            "聊天区高 {rows} px，翻页会自动减少每次滚动的格数（更慢，但不漏消息）"
        ))
    }
    if f64::from(rows) < per_notch * 1.5 {
        notes.push(format!(
            "聊天区只有 {rows} px，比两格滚轮还矮，建议把企业微信窗口拉高"
        ))
    }
    Ok(
        json!({"ok":checks.iter().all(|c|c["ok"]==true),"chat":[r.left,r.top,r.right,r.bottom],"size":[p.width,p.height],"messages":base.len(),"others":base.iter().filter(|m|m.side=="left").count(),"checks":checks,"notes":notes}),
    )
}
