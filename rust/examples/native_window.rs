//! Verify native window-title recognition on saved whole-window RGB captures.
#[cfg(all(windows, feature = "native-ocr"))]
fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    use answer_autopilot::cursor::{
        controls::{self, Rect},
        desktop::read_view,
        pixels::Pixels,
    };
    use answer_vision::{detector::PageOcr, photos};
    use serde_json::{Value, json};
    use std::{io, path::Path};
    let input: Value = serde_json::from_reader(io::stdin().lock())?;
    let path = |k: &str| Path::new(input[k].as_str().expect("path"));
    let mut ocr = PageOcr::open(path("runtime"), path("models"))?;
    let groups: Vec<String> = serde_json::from_value(input["groups"].clone())?;
    let mut outputs = Vec::new();
    for file in input["files"].as_array().ok_or("files")? {
        let image = photos::load(Path::new(file.as_str().ok_or("file")?))?;
        let (w, h) = image.dimensions();
        let pixels = Pixels {
            rgb: image.into_raw(),
            width: w as usize,
            height: h as usize,
            scale_x: 1.,
            scale_y: 1.,
        };
        let view = read_view(&pixels, &mut ocr)?;
        let l = view.layout;
        let rect = |r: Rect| [r.left, r.top, r.right, r.bottom];
        outputs.push(json!({"chat":rect(l.chat),"header":rect(l.header),"sidebar":rect(l.sidebar),"composer":rect(l.composer),"background":l.background,
            "box":rect(controls::title_box(&l)),"title":view.title,"matches":groups.iter().map(|g|controls::title_matches(&view.title,g,&groups)).collect::<Vec<_>>(),
            "editor":controls::editor_point(&l),"button":[view.composer.send,view.composer.enabled,view.composer.blank]}));
    }
    serde_json::to_writer(io::stdout().lock(), &outputs)?;
    Ok(())
}
#[cfg(not(all(windows, feature = "native-ocr")))]
fn main() {
    panic!("build with --features native-ocr on Windows")
}
