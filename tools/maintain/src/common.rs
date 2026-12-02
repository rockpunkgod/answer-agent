use anyhow::{Context, Result, bail};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    env,
    ffi::OsString,
    fs,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use walkdir::WalkDir;

pub type Env = BTreeMap<String, String>;

pub fn root() -> PathBuf {
    let here = env::current_dir().unwrap_or_default();
    let source = Path::new(env!("CARGO_MANIFEST_DIR"));
    for anchor in [here.as_path(), source] {
        if let Some(dir) = anchor.ancestors().find(|p| {
            p.join("VERSION").is_file()
                && p.join("rust/Cargo.toml").is_file()
                && p.join("tools/maintain/Cargo.toml").is_file()
        }) {
            return dir.to_owned();
        }
    }
    source.parent().unwrap().parent().unwrap().to_owned()
}

pub fn git_info() -> Result<Value> {
    let root = root();
    let git = |a: &[&str]| {
        Command::new("git")
            .args(a)
            .current_dir(&root)
            .output()
            .context("git")
    };
    let field = |a: &[&str]| -> String {
        git(a)
            .ok()
            .filter(|r| r.status.success())
            .map(|r| String::from_utf8_lossy(&r.stdout).trim().to_owned())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "unknown".into())
    };
    let sha = field(&["rev-parse", "--short=12", "HEAD"]);
    let branch = field(&["rev-parse", "--abbrev-ref", "HEAD"]);
    let version = fs::read_to_string(root.join("VERSION")).unwrap_or_else(|_| "unknown".into());
    let version = version.trim();
    let state = git(&["status", "--porcelain=v1", "-z", "--untracked-files=all"])?;
    let mut staged = vec![];
    let mut unstaged = vec![];
    let mut untracked = vec![];
    let mut entries = state.stdout.split(|b| *b == 0);
    while let Some(entry) = entries.next() {
        if entry.len() < 4 {
            continue;
        }
        let name = String::from_utf8_lossy(&entry[3..]).into_owned();
        let (x, y) = (entry[0], entry[1]);
        if x == b'?' && y == b'?' {
            untracked.push(name);
            continue;
        }
        if x != b' ' {
            staged.push(name.clone())
        }
        if y != b' ' {
            unstaged.push(name)
        }
        if matches!(x, b'R' | b'C') || matches!(y, b'R' | b'C') {
            entries.next();
        }
    }
    let dirty = !state.status.success()
        || !(staged.is_empty() && unstaged.is_empty() && untracked.is_empty());
    Ok(
        json!({"version":version,"display_version":format!("{version}+{sha}{}",if dirty {"-dirty"}else{""}),"git_sha":sha,"git_branch":branch,"git_dirty":dirty,
        "dirty_details":{"staged":staged,"unstaged":unstaged,"untracked":untracked}}),
    )
}

fn dir_env(name: &str) -> Option<PathBuf> {
    env::var_os(name).map(PathBuf::from).filter(|p| p.is_dir())
}
fn set_path(env: &mut Env, key: &str, path: &Path) {
    env.insert(key.into(), path.to_string_lossy().into_owned());
}
fn prepend(env: &mut Env, paths: Vec<PathBuf>) -> Result<()> {
    let original = OsString::from(env.get("PATH").cloned().unwrap_or_default());
    let all = paths.into_iter().chain(env::split_paths(&original));
    env.insert(
        "PATH".into(),
        env::join_paths(all)?.to_string_lossy().into_owned(),
    );
    Ok(())
}
pub(crate) fn executable(name: &str, env: &Env) -> PathBuf {
    let name = Path::new(name);
    if name.components().count() > 1 {
        return name.into();
    }
    for dir in env::split_paths(&OsString::from(
        env.get("PATH").cloned().unwrap_or_default(),
    )) {
        let p = dir.join(name);
        if p.is_file() {
            return p;
        }
        if cfg!(windows) && p.extension().is_none() && p.with_extension("exe").is_file() {
            return p.with_extension("exe");
        }
    }
    name.to_owned()
}
pub fn build_rust_env(native_ocr: bool) -> Result<(Env, bool)> {
    let mut env: Env = env::vars_os()
        .filter_map(|(k, v)| Some((k.into_string().ok()?, v.into_string().ok()?)))
        .collect();
    if cfg!(windows)
        && let Some(key) = env.keys().find(|k| k.eq_ignore_ascii_case("PATH")).cloned()
        && key != "PATH"
        && let Some(p) = env.remove(&key)
    {
        env.insert("PATH".into(), p);
    }
    let mut offline = false;
    if !executable("cargo", &env).is_file()
        && let Some(b) =
            dir_env("AA_RUST_TOOLCHAIN_ROOT").filter(|p| p.join("cargo/bin/cargo.exe").is_file())
    {
        let mut choices: Vec<_> = fs::read_dir(b.join("llvm"))
            .into_iter()
            .flatten()
            .flatten()
            .filter(|e| e.file_name().to_string_lossy().starts_with("clang+llvm-"))
            .map(|e| e.path().join("bin"))
            .filter(|p| p.is_dir())
            .collect();
        choices.sort();
        let llvm = choices.pop().unwrap_or_else(|| b.join("llvm/bin"));
        let cache = dir_env("AA_CARGO_CACHE_DIR");
        offline = cache.is_some();
        set_path(&mut env, "RUSTUP_HOME", &b.join("rustup"));
        set_path(
            &mut env,
            "CARGO_HOME",
            &cache.unwrap_or_else(|| b.join("cargo")),
        );
        let mut paths = vec![];
        if llvm.is_dir() {
            paths.push(llvm.clone())
        }
        paths.push(b.join("cargo/bin"));
        prepend(&mut env, paths)?;
        let libs = b.join("msvc-libs");
        if libs.is_dir() {
            for (key, paths) in [
                (
                    "LIB",
                    vec!["crt/lib/x86_64", "sdk/lib/ucrt/x86_64", "sdk/lib/um/x86_64"],
                ),
                (
                    "INCLUDE",
                    vec![
                        "crt/include",
                        "sdk/include/ucrt",
                        "sdk/include/shared",
                        "sdk/include/um",
                        "sdk/include/winrt",
                    ],
                ),
            ] {
                env.insert(
                    key.into(),
                    env::join_paths(paths.iter().map(|p| libs.join(p)))?
                        .to_string_lossy()
                        .into_owned(),
                );
            }
        }
        for (k, p) in [
            (
                "CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER",
                b.join("link.exe"),
            ),
            ("CC_x86_64_pc_windows_msvc", llvm.join("clang-cl.exe")),
            ("CXX_x86_64_pc_windows_msvc", llvm.join("clang-cl.exe")),
            ("AR_x86_64_pc_windows_msvc", llvm.join("llvm-lib.exe")),
        ] {
            if p.is_file() {
                set_path(&mut env, k, &p)
            }
        }
    }
    env.entry("CARGO_TARGET_DIR".into()).or_insert_with(|| {
        std::env::temp_dir()
            .join("answer-autopilot-msvc-target")
            .to_string_lossy()
            .into_owned()
    });
    if native_ocr && let Some(v) = dir_env("AA_VISION_DEPS_ROOT") {
        for (k, path) in [
            ("TURBOJPEG_INCLUDE_DIR", "jpeg-turbo-vc/include"),
            ("TURBOJPEG_LIB_DIR", "jpeg-turbo-vc/lib-static"),
            ("OPENCV_BUILD", "opencv-sdk/opencv/build"),
            ("XSS_INCLUDE", "x86-simd-sort/src"),
            ("FREETYPE_SOURCE", "freetype-VER-2-14-3"),
            ("ZLIB_NG_BUILD", "zlib-ng-build"),
        ] {
            set_path(&mut env, k, &v.join(path))
        }
        env.insert("TURBOJPEG_STATIC".into(), "1".into());
        env.insert("TURBOJPEG_SOURCE".into(), "explicit".into());
        let flags = env.entry("CXXFLAGS".into()).or_default();
        if !flags.split_whitespace().any(|f| f == "/EHsc") {
            *flags = format!("{flags} /EHsc").trim().into();
        }
        prepend(
            &mut env,
            vec![v.join("opencv-sdk/opencv/build/x64/vc16/bin")],
        )?;
    }
    if env.get("CI").is_some_and(|v| !v.is_empty()) {
        offline = false
    }
    Ok((env, offline))
}

pub fn tool_version(name: &str, args: &[&str], env: &Env) -> String {
    let result = (|| -> Result<String> {
        let mut child = Command::new(executable(name, env))
            .args(args)
            .envs(env)
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()?;
        let limit = Instant::now() + Duration::from_secs(15);
        while child.try_wait()?.is_none() {
            if Instant::now() >= limit {
                let _ = child.kill();
                let _ = child.wait();
                bail!("version probe timed out")
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        let output = child.wait_with_output()?;
        if !output.status.success() {
            bail!("version probe failed")
        }
        Ok(String::from_utf8_lossy(&output.stdout)
            .trim()
            .lines()
            .next()
            .unwrap_or("ok")
            .trim()
            .to_owned())
    })();
    result.unwrap_or_else(|_| "unavailable".into())
}

pub fn host_os(env: &Env) -> String {
    if cfg!(windows) {
        tool_version("cmd.exe", &["/d", "/c", "ver"], env)
    } else {
        tool_version("uname", &["-sr"], env)
    }
}
pub fn write_file(path: &Path, bytes: impl AsRef<[u8]>) -> Result<()> {
    if let Some(p) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        fs::create_dir_all(p)?;
    }
    fs::write(path, bytes).with_context(|| format!("write {}", path.display()))
}
pub fn write_json(path: &Path, value: &Value) -> Result<()> {
    write_file(path, format!("{}\n", serde_json::to_string_pretty(value)?))
}

pub fn privacy_scan(root: &Path, check_git_files: bool) -> Result<Value> {
    use regex::Regex;
    let mut findings = Vec::new();
    let mut count = 0usize;
    let mut note = |kind: &str, file: &str, line: usize| {
        count += 1;
        if findings.len() < 50 {
            findings.push(json!({"kind":kind,"file":file,"line":line}))
        }
    };
    let scanner = match Command::new("gitleaks")
        .args(["detect", "--no-git", "--source"])
        .arg(root)
        .args(["--exit-code", "1", "--redact"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
        Err(e) => return Err(e.into()),
        Ok(mut child) => {
            let deadline = Instant::now() + Duration::from_secs(60);
            loop {
                if let Some(s) = child.try_wait()? {
                    if !s.success() {
                        note(
                            "gitleaks_finding",
                            &root.file_name().unwrap_or_default().to_string_lossy(),
                            0,
                        )
                    }
                    break;
                }
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    bail!("gitleaks timed out")
                }
                std::thread::sleep(Duration::from_millis(40));
            }
            Some("gitleaks")
        }
    };
    let mut files = Vec::new();
    if check_git_files {
        let out = Command::new("git")
            .args([
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ])
            .current_dir(root)
            .output()?;
        if !out.status.success() {
            bail!("git ls-files failed while checking repository privacy")
        }
        for s in out.stdout.split(|b| *b == 0).filter(|b| !b.is_empty()) {
            let rel = String::from_utf8(s.to_vec())?;
            if root.join(&rel).is_file() {
                files.push(rel)
            }
        }
    } else {
        for entry in WalkDir::new(root).into_iter().filter_entry(|e| {
            e.depth() == 0
                || !matches!(
                    e.file_name().to_str(),
                    Some(".git" | "target" | "node_modules" | "__pycache__" | "test-results")
                )
        }) {
            let entry = entry?;
            if entry.file_type().is_file() {
                files.push(
                    entry
                        .path()
                        .strip_prefix(root)?
                        .to_string_lossy()
                        .replace('\\', "/"),
                )
            }
        }
    }
    files.sort();
    let tokens = if let Some(path) = env::var_os("AA_PRIVACY_BLOCKLIST_FILE")
        .map(PathBuf::from)
        .filter(|p| p.is_file())
    {
        fs::read_to_string(path)?
            .lines()
            .map(str::trim)
            .filter(|s| !s.is_empty() && !s.starts_with('#'))
            .map(str::to_owned)
            .collect()
    } else {
        Vec::new()
    };
    let rules = [
        ("cn_mobile_number", Regex::new(r"1[3-9]\d{9}")?),
        ("api_key", Regex::new(r"\bsk-[A-Za-z0-9_-]{16,}\b")?),
        (
            "private_key",
            Regex::new(r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY")?,
        ),
        (
            "personal_host_path",
            Regex::new(r"(?i)[A-Z]:[/\\](?:ProgramData|CodexTaskTemp|Users[/\\][A-Z0-9_.-]+)")?,
        ),
    ];
    for rel in &files {
        let ext = Path::new(rel)
            .extension()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if matches!(
            ext.as_str(),
            "db" | "sqlite" | "sqlite3" | "key" | "pem" | "p12" | "pfx" | "log" | "jpg" | "jpeg"
        ) {
            note("forbidden_private_file", rel, 0);
            continue;
        }
        let allowed = [
            "helpdesk/autopilot/ui/",
            "rust/resources/",
            "_internal/helpdesk/autopilot/ui/",
        ]
        .iter()
        .any(|p| rel.to_ascii_lowercase().starts_with(p));
        if check_git_files && ext == "png" && !allowed {
            note("unapproved_png_in_repo", rel, 0);
            continue;
        }
        if matches!(
            ext.as_str(),
            "png"
                | "bmp"
                | "gif"
                | "webp"
                | "exe"
                | "dll"
                | "onnx"
                | "pdf"
                | "zip"
                | "lock"
                | "ico"
                | "woff"
                | "woff2"
                | "ttf"
        ) {
            continue;
        }
        let bytes = fs::read(root.join(rel))?;
        let Ok(text) = std::str::from_utf8(&bytes) else {
            continue;
        };
        for (id, rx) in &rules {
            for m in rx.find_iter(text) {
                if *id == "cn_mobile_number" {
                    let hex = |b: &u8| b.is_ascii_hexdigit();
                    let valid = !text.as_bytes()[..m.start()].last().is_some_and(hex)
                        && !text.as_bytes()[m.end()..].first().is_some_and(hex);
                    let test = rel.starts_with("tests/")
                        || rel.starts_with("rust/tests/")
                        || rel.starts_with("tools/maintain/tests/");
                    if !valid || test && m.as_str() == concat!("138", "00138000") {
                        continue;
                    }
                }
                note(
                    id,
                    rel,
                    1 + text[..m.start()].bytes().filter(|b| *b == b'\n').count(),
                );
            }
        }
        for (i, literal) in tokens.iter().enumerate() {
            if let Some(at) = text.find(literal) {
                note(
                    &format!("local_blocklist_rule_{}", i + 1),
                    rel,
                    1 + text[..at].bytes().filter(|b| *b == b'\n').count(),
                )
            }
        }
    }
    Ok(
        json!({"passed":count==0,"scanned_files":files.len(),"external_scanner":scanner,"finding_count":count,"findings":findings}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn privacy_gate_reports_locations_without_echoing_sensitive_text() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let phone = ["139", "0000", "0101"].concat();
        let key = format!("sk-{}", "x".repeat(18));
        fs::write(dir.path().join("message.txt"), format!("{phone}\n{key}"))?;
        fs::write(dir.path().join("copy.db"), [])?;
        let result = privacy_scan(dir.path(), false)?;
        assert_eq!(result["passed"], false);
        let findings = result["findings"].as_array().unwrap();
        for kind in ["cn_mobile_number", "api_key", "forbidden_private_file"] {
            assert!(findings.iter().any(|f| f["kind"] == kind));
        }
        let serialized = result.to_string();
        assert!(!serialized.contains(&phone) && !serialized.contains(&key));
        Ok(())
    }
}
