//! WeCom screen and ordinary workbench input; caller validates current takeover ownership first.
use crate::{
    cursor::{
        pixels::Pixels,
        wecom::{Frame, Window},
    },
    history_api::ApiError,
};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{LazyLock, Mutex},
    time::{Duration, Instant},
};
fn bad(e: impl ToString) -> ApiError {
    ApiError::bad(e.to_string())
}
#[derive(Default)]
struct Screen {
    window: Window,
    frame: Option<Frame>,
    at: Option<Instant>,
    jpeg: HashMap<u32, Vec<u8>>,
}
static SCREEN: LazyLock<Mutex<Screen>> = LazyLock::new(|| Mutex::new(Screen::default()));
impl Screen {
    fn refresh(&mut self, age: Duration) -> Result<(), ApiError> {
        if self.frame.is_none() || self.at.is_none_or(|t| t.elapsed() > age) {
            self.frame = Some(self.window.capture().map_err(bad)?);
            self.at = Some(Instant::now());
            self.jpeg.clear();
        }
        Ok(())
    }
}
fn number(v: &Value, default: f64) -> Result<f64, ApiError> {
    if v.is_null() {
        return Ok(default);
    }
    v.as_f64()
        .or_else(|| v.as_str().and_then(|v| v.trim().parse().ok()))
        .ok_or_else(|| bad("坐标或次数格式不对"))
}
pub fn input(body: &Value) -> Result<Value, ApiError> {
    let mut state = SCREEN.lock().unwrap();
    state.refresh(Duration::from_secs(5))?;
    let Screen {
        frame, window, at, ..
    } = &mut *state;
    let frame = frame.as_ref().unwrap();
    let point = (
        number(&body["x"], 0.)?.clamp(0., 1.) * frame.pixels.width as f64,
        number(&body["y"], 0.)?.clamp(0., 1.) * frame.pixels.height as f64,
    );
    match body["kind"].as_str().unwrap_or("") {
        "tap" | "double" => window
            .click(frame, point, body["kind"] == "double")
            .map_err(bad)?,
        "scroll" => {
            let n = number(&body["notches"], 0.)?.clamp(-15., 15.) as i32;
            if n != 0 {
                window.scroll(frame, point, n).map_err(bad)?;
            }
        }
        "text" => {
            let text = body["text"]
                .as_str()
                .unwrap_or("")
                .chars()
                .take(2000)
                .collect::<String>();
            if !text.is_empty() {
                window.type_text(&text).map_err(bad)?;
            }
        }
        "key" => {
            let k = body["key"].as_str().unwrap_or("");
            if !["enter", "back", "delete", "escape", "home", "end", "down"].contains(&k) {
                return Err(bad("不支持的按键"));
            }
            window
                .key(k, number(&body["times"], 1.)?.clamp(1., 50.) as usize)
                .map_err(bad)?;
        }
        _ => return Err(bad("不支持的操作")),
    }
    *at = None;
    Ok(json!({"ok":true}))
}
pub fn archived_jpeg(pix: &Pixels, width: u32) -> Result<Vec<u8>, ApiError> {
    let width = width.clamp(320, 1600).min(pix.width as u32);
    let height =
        ((pix.height as f64 * f64::from(width) / pix.width as f64).round_ties_even() as u32).max(1);
    #[cfg(feature = "native-ocr")]
    {
        let bytes = if width == pix.width as u32 {
            pix.rgb.clone()
        } else {
            answer_vision::photos::resize_pixels(
                &pix.rgb,
                pix.width,
                pix.height,
                3,
                width as usize,
                height as usize,
            )
        };
        let image = image::RgbImage::from_raw(width, height, bytes)
            .ok_or_else(|| bad("窗口截图像素无效"))?;
        answer_vision::photos::jpeg_bytes(&image, 60, true).map_err(bad)
    }
    #[cfg(not(feature = "native-ocr"))]
    {
        let _ = (width, height);
        Err(ApiError {
            status: 503,
            message: "此构建未包含原生图像编码".into(),
        })
    }
}
pub fn capture(width: Option<&str>) -> Result<Vec<u8>, ApiError> {
    let width = match width.filter(|s| !s.is_empty()) {
        Some(s) => s
            .trim()
            .parse::<i64>()
            .map_err(|_| bad(format!("invalid literal for int() with base 10: '{s}'")))?,
        None => 720,
    }
    .clamp(320, 1600) as u32;
    let mut state = SCREEN.lock().unwrap();
    state.refresh(Duration::from_millis(200))?;
    if !state.jpeg.contains_key(&width) {
        let image = archived_jpeg(&state.frame.as_ref().unwrap().pixels, width)?;
        state.jpeg.insert(width, image);
    }
    Ok(state.jpeg[&width].clone())
}
#[cfg(feature = "native-ocr")]
pub mod diagnostics;
pub fn test(layout: bool) -> Value {
    let start = Instant::now();
    let result = (|| {
        #[cfg(feature = "native-ocr")]
        {
            let frame = Window::new().capture().map_err(bad)?;
            diagnostics::diagnose(&frame.pixels, layout)
        }
        #[cfg(not(feature = "native-ocr"))]
        {
            Err::<Value, _>(bad("此构建未包含原生桌面 OCR"))
        }
    })();
    let mut value = result.unwrap_or_else(|e| json!({"ok":false,"error":e.message}));
    if layout {
        value["seconds"] = json!((start.elapsed().as_secs_f64() * 10.).round_ties_even() / 10.)
    }
    value
}
