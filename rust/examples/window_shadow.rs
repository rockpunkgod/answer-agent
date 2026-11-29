//! Exercise only a private test window or file-backed archived screenshot pixels.
#[cfg(windows)]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    use answer_autopilot::cursor::{controls, layout, pixels::Pixels, wecom::Window};
    use serde_json::{Value, json};
    use sha2::{Digest, Sha256};
    use std::io::{self, BufRead, Write};
    use windows_sys::Win32::{Foundation::HWND, UI::WindowsAndMessaging::GetClassNameW};
    let mut out = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let describe = |p: &Pixels| {
            json!({"width":p.width,"height":p.height,
            "scale":[p.scale_x,p.scale_y],"sha256":format!("{:x}",Sha256::digest(&p.rgb)),
            "points":[p.click_lparam((12.5,31.5)),p.click_lparam((188.5,341.0)),p.click_lparam((-3.0,50000.0))]})
        };
        let result = if let Some(id) = v["hwnd"].as_i64() {
            let mut name = [0u16; 128];
            // SAFETY: class name is copied into this buffer; other window classes cannot receive verification input.
            let n = unsafe { GetClassNameW(id as HWND, name.as_mut_ptr(), name.len() as i32) };
            if String::from_utf16_lossy(&name[..n as usize]) != "AnswerRustPrivateMessageReplay" {
                return Err("private test window required".into());
            }
            let mut window = Window::fixed(id as isize);
            let frame = window.capture()?;
            window.click(&frame, (12.5, 31.5), true)?;
            window.type_text("老师A😀\r\nB\rC")?;
            window.key("end", 1)?;
            let delivered = window.scroll(&frame, (12.5, 31.5), -1)?;
            json!({"frame":describe(&frame.pixels),"wheel":delivered})
        } else {
            let data = std::fs::read(v["path"].as_str().ok_or("raw pixel path")?)?;
            let size = |i: usize| v["size"][i].as_u64().unwrap_or(0) as usize;
            let client = |i: usize| v["client"][i].as_i64().unwrap_or(0) as i32;
            match Pixels::from_bgrx(&data, size(0), size(1), (client(0), client(1))) {
                Ok(p) if v["layout"] == true => match layout::detect(&p) {
                    Ok(layout) => {
                        let rect = |r: controls::Rect| [r.left, r.top, r.right, r.bottom];
                        let mut ocr = Vec::new();
                        for row in v["ocr"].as_array().ok_or("ocr")? {
                            let n = |i: usize| row[0][i].as_i64().unwrap_or(0) as i32;
                            ocr.push(controls::OcrRow {
                                bounds: controls::Rect {
                                    left: n(0),
                                    top: n(1),
                                    right: n(2),
                                    bottom: n(3),
                                },
                                text: row[1].as_str().ok_or("text")?.into(),
                                confidence: row[2].as_f64().ok_or("score")?,
                            });
                        }
                        let title = controls::read_title(&ocr, &layout);
                        let names: Vec<String> = serde_json::from_value(v["groups"].clone())?;
                        let matches: Vec<_> = names
                            .iter()
                            .map(|name| controls::title_matches(&title, name, &names))
                            .collect();
                        let button = controls::inspect_composer(&p, &layout);
                        json!({"chat":rect(layout.chat),"header":rect(layout.header),"sidebar":rect(layout.sidebar),"composer":rect(layout.composer),
                            "background":layout.background,"box":rect(controls::title_box(&layout)),"title":title,"matches":matches,
                            "editor":controls::editor_point(&layout),"button":[button.send,button.enabled,button.blank]})
                    }
                    Err(err) => json!({"error":err}),
                },
                Ok(p) => describe(&p),
                Err(e) => json!({"error":e}),
            }
        };
        serde_json::to_writer(&mut out, &result)?;
        out.write_all(b"\n")?;
        out.flush()?;
    }
    Ok(())
}
#[cfg(not(windows))]
fn main() {}
