//! Read-only static files for the existing desktop workbench.
use std::{fs, io, path::Path};

pub fn get(root: &Path, request_target: &str) -> io::Result<Option<(&'static str, Vec<u8>)>> {
    let path = request_target.split(['?', '#']).next().unwrap_or_default();
    let name = if path.is_empty() || path == "/" {
        "index.html"
    } else {
        path.trim_start_matches('/')
    };
    if !root.is_dir() {
        macro_rules! asset {
            ($mime:literal,$file:literal) => {
                Some((
                    $mime,
                    include_bytes!(concat!("../../helpdesk/autopilot/ui/", $file)).to_vec(),
                ))
            };
        }
        return Ok(match name {
            "index.html" => asset!("text/html; charset=utf-8", "index.html"),
            "pair.html" => asset!("text/html; charset=utf-8", "pair.html"),
            "app.js" => asset!("text/javascript; charset=utf-8", "app.js"),
            "app.css" => asset!("text/css; charset=utf-8", "app.css"),
            "manifest.webmanifest" => asset!("application/manifest+json", "manifest.webmanifest"),
            "icon-192.png" => asset!("image/png", "icon-192.png"),
            "icon-512.png" => asset!("image/png", "icon-512.png"),
            "apple-touch-icon.png" => asset!("image/png", "apple-touch-icon.png"),
            _ => None,
        });
    }
    let resolved = match root.join(name).canonicalize() {
        Ok(candidate) => candidate,
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
            ) =>
        {
            return Ok(None);
        }
        Err(e) => return Err(e),
    };
    if !resolved.is_file() || !resolved.starts_with(root.canonicalize()?) {
        return Ok(None);
    }
    let mime = match resolved
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase()
        .as_str()
    {
        "html" => "text/html; charset=utf-8",
        "js" => "text/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "webmanifest" => "application/manifest+json",
        "png" => "image/png",
        _ => "application/octet-stream",
    };
    Ok(Some((mime, fs::read(resolved)?)))
}
