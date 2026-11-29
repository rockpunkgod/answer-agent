//! Read-only static files for the existing desktop workbench.
use std::{fs, io, path::Path};

pub fn get(root: &Path, request_target: &str) -> io::Result<Option<(&'static str, Vec<u8>)>> {
    let path = request_target.split(['?', '#']).next().unwrap_or_default();
    let name = if path.is_empty() || path == "/" {
        "index.html"
    } else {
        path.trim_start_matches('/')
    };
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
