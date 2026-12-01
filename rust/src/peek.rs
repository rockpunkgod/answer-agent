use crate::cursor::{chat, desktop::read_view, pixels::Pixels, wecom::Window};
use answer_vision::detector::PageOcr;
use std::{fmt::Write, path::Path};

fn quoted(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in text.chars() {
        match c {
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\\' => out.push_str("\\\\"),
            ch if ch == quote => {
                out.push('\\');
                out.push(ch);
            }
            ch if ch.is_control() || ch != ' ' && ch.is_whitespace() => {
                let n = u32::from(ch);
                if n <= 255 {
                    write!(out, "\\x{n:02x}").unwrap();
                } else if n <= 65535 {
                    write!(out, "\\u{n:04x}").unwrap();
                } else {
                    write!(out, "\\U{n:08x}").unwrap();
                }
            }
            ch => out.push(ch),
        }
    }
    out.push(quote);
    out
}
fn flag(b: bool) -> &'static str {
    if b { "True" } else { "False" }
}
pub fn render(pixels: &Pixels, ocr: &mut PageOcr) -> Result<String, String> {
    let view = read_view(pixels, ocr).map_err(|e| e.to_string())?;
    let read = chat::parse_chat(pixels, &view.layout, ocr, None, 0).map_err(|e| e.to_string())?;
    let mut out = format!("title: {}\n", view.title);
    for m in read.messages {
        let text = m.text.chars().take(70).collect::<String>();
        writeln!(
            out,
            "{:<6} {:<5} {:<14} cut={} {}",
            m.side,
            m.kind,
            quoted(&m.sender),
            flag(m.cut),
            quoted(&text)
        )
        .expect("string write");
    }
    let send = view
        .composer
        .send
        .map(|(x, y)| format!("({}, {})", x as i32, y as i32))
        .unwrap_or_else(|| "None".into());
    writeln!(
        out,
        "composer: Composer(send={send}, enabled={}, blank={})",
        flag(view.composer.enabled),
        flag(view.composer.blank)
    )
    .unwrap();
    Ok(out)
}
pub fn current(exe: &Path) -> Result<String, String> {
    let (rt, models) = crate::service::ocr_files(exe);
    let frame = Window::new().capture().map_err(|e| e.to_string())?;
    let mut ocr = PageOcr::open(&rt, &models).map_err(|e| e.to_string())?;
    render(&frame.pixels, &mut ocr)
}
