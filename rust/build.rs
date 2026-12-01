use std::fs;
use std::path::Path;
use std::process::Command;

fn git_output(args: &[&str]) -> Option<String> {
    let out = Command::new("git").args(args).output().ok()?;
    if !out.status.success() {
        return None;
    }
    Some(String::from_utf8_lossy(&out.stdout).trim().to_owned())
}

fn main() {
    let version_file = Path::new("../VERSION");
    // Always re-evaluate Git working tree state (unstaged, staged, untracked) on every build
    // so Cargo incremental cache can NEVER serve stale version/dirty identity.
    // Because AA_BUILD_TIME uses a deterministic commit timestamp unless explicitly overridden,
    // unchanged Git state emits identical rustc-env values and avoids redundant rustc recompiles.
    println!("cargo:rerun-if-changed=__aa_always_check_git_state__");
    println!("cargo:rerun-if-changed=../VERSION");
    println!("cargo:rerun-if-env-changed=AA_BUILD_TIME");

    let release_version = fs::read_to_string(version_file)
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| env!("CARGO_PKG_VERSION").to_owned());

    let git_sha = git_output(&["rev-parse", "--short=12", "HEAD"])
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "unknown".into());

    // Fail-closed: if `git status` cannot run, mark dirty rather than falsely reporting clean.
    let git_dirty = git_output(&["status", "--porcelain=v1", "--untracked-files=all"])
        .map(|s| !s.is_empty())
        .unwrap_or(true);

    let display_version = if git_dirty {
        format!("{release_version}+{git_sha}-dirty")
    } else {
        format!("{release_version}+{git_sha}")
    };

    let build_time = std::env::var("AA_BUILD_TIME")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .or_else(|| git_output(&["log", "-1", "--format=%cI", "HEAD"]).filter(|s| !s.is_empty()))
        .unwrap_or_else(|| "unknown".into());

    let target = std::env::var("TARGET").unwrap_or_else(|_| "unknown".into());

    println!("cargo:rustc-env=AA_RELEASE_VERSION={release_version}");
    println!("cargo:rustc-env=AA_DISPLAY_VERSION={display_version}");
    println!("cargo:rustc-env=AA_GIT_SHA={git_sha}");
    println!("cargo:rustc-env=AA_GIT_DIRTY={git_dirty}");
    println!("cargo:rustc-env=AA_BUILD_TIME={build_time}");
    println!("cargo:rustc-env=AA_TARGET_PLATFORM={target}");
    println!("cargo:rustc-env=AA_SCHEMA_VERSION=1");
    println!("cargo:rustc-env=AA_CONFIG_VERSION=1");
}
