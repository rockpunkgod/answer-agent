//! Archived source-window capture replay. No window is opened, selected or controlled.
#[cfg(all(windows, feature = "native-ocr"))]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    use answer_autopilot::{
        cursor::pixels::Pixels,
        service::screen::{archived_jpeg, diagnostics},
    };
    use answer_vision::detector::PageOcr;
    use serde_json::{Value, json};
    use sha2::{Digest, Sha256};
    use std::{
        io::{self, BufRead},
        path::PathBuf,
    };
    let args: Vec<PathBuf> = std::env::args_os().skip(1).map(PathBuf::from).collect();
    let mut ocr = PageOcr::open(&args[0], &args[1]).map_err(|e| e.to_string())?;
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let im = image::open(v["image"].as_str().ok_or("image")?)?.into_rgb8();
        let p = Pixels {
            width: im.width() as usize,
            height: im.height() as usize,
            rgb: im.into_raw(),
            scale_x: 1.,
            scale_y: 1.,
        };
        let sizes = [320, 720, 1600].map(|w| {
            archived_jpeg(&p, w)
                .map(|b| format!("{:x}", Sha256::digest(b)))
                .map_err(|e| e.message)
        });
        let chat = diagnostics::archived(&p, false, &mut ocr).map_err(|e| e.message);
        let layout = if v["layout"] == true {
            Some(diagnostics::archived(&p, true, &mut ocr).map_err(|e| e.message))
        } else {
            None
        };
        println!("{}", json!({"jpeg":sizes,"chat":chat,"layout":layout}))
    }
    Ok(())
}
#[cfg(not(all(windows, feature = "native-ocr")))]
fn main() {
    eprintln!("screen_contract requires --features native-ocr on Windows");
    std::process::exit(2)
}
