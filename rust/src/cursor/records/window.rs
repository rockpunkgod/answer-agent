use super::{
    Entry, Result, Row, body_top, crop, err, loading,
    pages::{Page, assemble, page_shift},
    parse_record, pending_photo, photo_regions,
};
use crate::cursor::{
    chat::{ChatMessage, frame_crop},
    desktop::DesktopWindow,
    ledger,
    navigation::Screen,
    sidebar::rect,
    wecom::{self, Frame, Window, WindowId},
};
use answer_vision::detector::PageOcr;
use image::RgbImage;
use rusqlite::Connection;
use serde_json::json;
use std::{
    collections::BTreeSet,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

pub type ScrollPosition = ((i32, i32, u32), i32);
/// The captured popup, its visible scrollbar and its own scroll wheel. Replay can leave the real desktop untouched.
pub trait RecordWindow {
    fn alive(&mut self) -> bool;
    fn heartbeat(&mut self);
    fn elapsed(&self) -> Duration;
    fn wait(&mut self, ms: u64);
    fn capture(&mut self) -> Result<(RgbImage, Vec<Row>)>;
    fn position(&mut self) -> Option<ScrollPosition>;
    fn scroll(&mut self, point: (f64, f64), notches: i32) -> Result<bool>;
}

pub fn read_pages(window: &mut impl RecordWindow, step: i32) -> Result<Vec<Entry>> {
    let end = window.elapsed() + Duration::from_secs(180);
    let mut pages: Vec<Page> = vec![];
    let mut header = None;
    let mut stationary = 0;
    let (mut area, mut offset) = (0u64, 0);
    let mut prev: Option<ScrollPosition> = None;
    let mut scale: Option<f64> = None;
    while pages.len() < 96 && window.elapsed() < end {
        let mut found = None;
        for _ in 0..if pages.is_empty() { 20 } else { 8 } {
            window.heartbeat();
            if !window.alive() {
                return Err(err("转发详情窗口已关闭或读取已中断"));
            }
            if window.elapsed() >= end {
                return Err(err("转发记录读取超时，未保存不完整记录"));
            }
            window.wait(800);
            let (shot, rows) = window.capture()?;
            if header.is_none() {
                if rows.is_empty() {
                    continue;
                }
                header = Some(body_top(&rows));
            }
            let top = header.unwrap();
            if top < 0 || top >= shot.height() as i32 {
                return Err(err("转发记录缺少正文区域"));
            }
            let view = crop(&shot, [0, top, shot.width() as i32, shot.height() as i32]);
            let (tiles, _) = photo_regions(&view, 0, false)?;
            let loading = tiles.iter().any(|&[x, y, r, b]| {
                (r - x).max(b - y) <= 142
                    && y > 2
                    && b < view.height() as i32 - 2
                    && pending_photo(&crop(&view, [x + 1, y + 1, r - 1, b - 1]))
            });
            if !loading {
                found = Some((view, rows));
                break;
            }
        }
        let Some((view, rows)) = found else {
            return Err(err("转发记录图片加载超时，未保存不完整记录"));
        };
        let top = header.unwrap();
        let point = (
            (view.width() / 2) as f64,
            (top + view.height() as i32 / 2) as f64,
        );
        let pos = window.position();
        if pages.is_empty() && pos.is_some_and(|(range, p)| p > range.0) {
            if !window.scroll(point, 6)? {
                return Err(err("转发记录向开头翻页超时"));
            }
            continue;
        }
        let delta = pos
            .zip(prev)
            .and_then(|((a, p), (b, q))| (a == b).then_some(p - q));
        if delta.is_none() {
            scale = None
        }
        let expected = delta.zip(scale).map(|(v, s)| v as f64 * s);
        let mut shift = None;
        if let Some(last) = pages.last() {
            shift = page_shift(&last.image, &view, None)?;
            if (shift.is_none() || shift == Some(0) && delta.is_some_and(|d| d != 0))
                && expected.is_some()
            {
                shift = page_shift(&last.image, &view, expected)?;
            }
            if let Some(p) = shift.filter(|&p| p > 0) {
                if let Some(d) = delta {
                    scale = (d > 0).then(|| p as f64 / d as f64);
                }
            }
            if shift == Some(0) && delta.is_some_and(|d| d != 0) {
                shift = None;
            }
            if shift.is_none() {
                return Err(err("转发记录翻页无法唯一衔接，保留卡片按较小步长重读"));
            }
        }
        prev = pos;
        if shift == Some(0) {
            stationary += 1;
            if stationary >= 2 {
                if pos.is_some_and(|(r, p)| i64::from(p) < i64::from(r.1) - i64::from(r.2) + 1) {
                    return Err(err("转发记录停在中途，未保存不完整记录"));
                }
                let (document, rows) = assemble(&pages)?;
                let entries = parse_record(&document, &rows, Some(0), true)?;
                if loading(&entries) {
                    return Err(err("转发记录仍含未加载的图片"));
                }
                if !window.alive() || window.elapsed() >= end {
                    return Err(err("转发记录读取中断或超时，未保存不完整记录"));
                }
                return Ok(entries);
            }
        } else {
            stationary = 0;
            offset += shift.unwrap_or(0);
            area += u64::from(view.width()) * u64::from(view.height());
            if area > 48_000_000 {
                return Err(err("转发记录超过本次读取容量，未保存不完整记录"));
            }
            let local = rows
                .into_iter()
                .filter(|r| r.0[1] + r.0[3] >= 2 * top)
                .map(|(b, s, c)| ([b[0], b[1] - top, b[2], b[3] - top], s, c))
                .collect();
            pages.push(Page {
                offset,
                image: view,
                rows: local,
            });
        }
        if !window.alive() {
            return Err(err("转发详情窗口已关闭或读取已中断"));
        }
        if !window.scroll(point, if stationary > 0 { -1 } else { -step })? {
            return Err(err("转发记录翻页超时，未保存不完整记录"));
        }
    }
    Err(err("转发记录读取达到翻页或时间上限，未保存不完整记录"))
}
struct Popup<'a> {
    viewer: Window,
    handle: WindowId,
    stop: &'a AtomicBool,
    ocr: Arc<Mutex<PageOcr>>,
    current: Option<Frame>,
    start: Instant,
    beat: &'a mut dyn FnMut(),
}
impl RecordWindow for Popup<'_> {
    fn alive(&mut self) -> bool {
        !self.stop.load(Ordering::Acquire) && wecom::record_windows().contains(&self.handle)
    }
    fn heartbeat(&mut self) {
        (self.beat)()
    }
    fn elapsed(&self) -> Duration {
        self.start.elapsed()
    }
    fn wait(&mut self, ms: u64) {
        std::thread::sleep(Duration::from_millis(ms));
    }
    fn capture(&mut self) -> Result<(RgbImage, Vec<Row>)> {
        if !self.alive() {
            return Err(err("转发详情窗口已关闭或读取已中断"));
        }
        let shot = self.viewer.capture().map_err(err)?;
        if shot.window != self.handle {
            return Err(err("转发详情窗口已变化"));
        }
        let image = frame_crop(
            &shot.pixels,
            rect(0, 0, shot.pixels.width as i32, shot.pixels.height as i32),
        )?;
        let rows = self
            .ocr
            .lock()
            .map_err(|_| err("本地识图线程已退出"))?
            .rows(&image, false, false)
            .map_err(|e| err(&e.to_string()))?;
        self.current = Some(shot);
        Ok((image, rows))
    }
    fn position(&mut self) -> Option<ScrollPosition> {
        wecom::scroll_info(self.handle)
    }
    fn scroll(&mut self, p: (f64, f64), n: i32) -> Result<bool> {
        if !self.alive() {
            return Err(err("转发详情窗口已关闭或读取已中断"));
        }
        self.viewer
            .scroll(
                self.current.as_ref().ok_or_else(|| err("转发详情未截图"))?,
                p,
                n,
            )
            .map_err(err)
    }
}
fn save_handles(db: &mut Connection, handles: &[WindowId]) -> Result<()> {
    let tx = db.transaction()?;
    ledger::put(&tx, "record_windows:ours", &json!(handles))?;
    tx.commit()?;
    Ok(())
}
pub fn read_record(
    db: &mut Connection,
    d: &mut DesktopWindow,
    s: &Screen,
    card: &ChatMessage,
    step: i32,
    stop: &AtomicBool,
    beat: &mut dyn FnMut(),
) -> Result<Vec<Entry>> {
    let owned = ledger::kv(db, "record_windows:ours")?
        .and_then(|v| serde_json::from_value::<BTreeSet<isize>>(v).ok())
        .unwrap_or_default();
    for h in wecom::record_windows() {
        if owned.contains(&h) {
            wecom::close_window(h)
        }
    }
    save_handles(db, &[])?;
    std::thread::sleep(Duration::from_millis(400));
    let already = wecom::record_windows().into_iter().collect::<BTreeSet<_>>();
    let [l, t, r, _] = card.bounds;
    d.window
        .click(&s.frame, (((l + r) / 2) as f64, (t + 12) as f64), true)
        .map_err(err)?;
    let mut appeared = vec![];
    for _ in 0..10 {
        std::thread::sleep(Duration::from_millis(500));
        appeared = wecom::record_windows()
            .into_iter()
            .filter(|h| !already.contains(h))
            .collect();
        if !appeared.is_empty() {
            break;
        }
    }
    let mut sorted = appeared.clone();
    sorted.sort();
    save_handles(db, &sorted)?;
    let Some(&handle) = appeared.first() else {
        return Err(err(
            "聊天记录窗口没有打开（若同一条记录已被人打开，企业微信不会再开新窗口）",
        ));
    };
    let mut window = Popup {
        viewer: Window::fixed(handle),
        handle,
        stop,
        ocr: d.ocr.clone(),
        current: None,
        start: Instant::now(),
        beat,
    };
    let result = read_pages(&mut window, step);
    let still = wecom::record_windows();
    for h in appeared {
        if still.contains(&h) {
            wecom::close_window(h)
        }
    }
    std::thread::sleep(Duration::from_millis(400));
    save_handles(db, &[])?;
    result
}
