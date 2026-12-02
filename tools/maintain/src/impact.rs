use crate::common::root;
use anyhow::Result;
use clap::Parser;
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};

const HIGH: &[&str] = &[
    "cursor::delivery",
    "cursor::ledger",
    "cursor::queue",
    "cursor::receipts",
    "store",
    "schema.sql",
    "intake",
    "answer_flow::verdict",
    "workbench_router::lan",
    "service::mail",
    "service::supervisor",
    "service::keeper",
];
const L2: &[&str] = &[
    "cursor",
    "intake",
    "duty",
    "segments",
    "answer_flow",
    "planning",
    "brain",
    "local_intent",
    "worker",
    "store",
    "config",
    "service",
    "workbench_router",
    "usage",
    "overview",
];

fn archmap() -> Value {
    let mut found = Vec::new();
    if let Some(path) = env::var_os("ARCHMAP_EXE")
        .map(PathBuf::from)
        .filter(|p| p.is_file())
    {
        found.push(path);
    }
    if let Some(releases) =
        env::var_os("ARCHMAP_RELEASES_DIR").and_then(|dir| fs::read_dir(dir).ok())
    {
        let mut paths: Vec<_> = releases
            .flatten()
            .map(|e| e.path().join("ArchMap.exe"))
            .filter(|p| p.is_file())
            .collect();
        paths.sort_by(|a, b| b.cmp(a));
        found.extend(paths);
    }
    found.truncate(3);
    let cli = env::var_os("PATH").and_then(|path| {
        env::split_paths(&path).find_map(|dir| {
            ["archmap", "ArchMap"].iter().find_map(|name| {
                let p = dir.join(format!("{name}{}", env::consts::EXE_SUFFIX));
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    if !p
                        .metadata()
                        .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
                    {
                        return None;
                    }
                }
                p.is_file().then_some(p)
            })
        })
    });
    json!({"cli_in_path":cli,"desktop_releases_found":found,"mode":if cli.is_some(){"cli"}else if found.is_empty(){"static_only"}else{"desktop_only_fallback_static"}})
}
fn module(file: &str) -> Option<String> {
    let path = file.replace('\\', "/");
    let inner = path.trim_start_matches("./").strip_prefix("rust/src/")?;
    if inner == "schema.sql" {
        return Some(inner.into());
    }
    let stem = inner.strip_suffix(".rs")?;
    Some(stem.strip_suffix("/mod").unwrap_or(stem).replace('/', "::"))
}
fn reverse_deps(repo: &Path) -> Result<BTreeMap<String, BTreeSet<String>>> {
    let mut reverse = BTreeMap::<String, BTreeSet<String>>::new();
    let pattern = Regex::new(r"\bcrate::([A-Za-z0-9_]+)(?:::([A-Za-z0-9_]+))?")?;
    let mut dirs = vec![repo.join("rust/src")];
    while let Some(dir) = dirs.pop() {
        if !dir.is_dir() {
            continue;
        }
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            let path = entry.path();
            if entry.file_type()?.is_dir() {
                dirs.push(path);
                continue;
            }
            if path.extension().and_then(|x| x.to_str()) != Some("rs") {
                continue;
            }
            let Some(caller) = module(&path.strip_prefix(repo)?.to_string_lossy()) else {
                continue;
            };
            let bytes = fs::read(path)?;
            for capture in pattern.captures_iter(&String::from_utf8_lossy(&bytes)) {
                let top = &capture[1];
                let sub = capture.get(2).map(|s| s.as_str()).filter(|s| {
                    *s != "self" && *s != "super" && s.as_bytes()[0].is_ascii_lowercase()
                });
                for target in
                    std::iter::once(top.to_owned()).chain(sub.map(|s| format!("{top}::{s}")))
                {
                    if target != caller {
                        reverse.entry(target).or_default().insert(caller.clone());
                    }
                }
            }
        }
    }
    Ok(reverse)
}
fn changed(repo: &Path, base: Option<&str>) -> Result<Vec<String>> {
    let mut cmd = Command::new("git");
    cmd.current_dir(repo);
    if let Some(base) = base {
        cmd.args(["diff", "--name-only", "-z", base]);
    } else {
        cmd.args(["status", "--porcelain=v1", "-z"]);
    }
    let output = cmd.output()?;
    if !output.status.success() {
        return Ok(vec![]);
    }
    let text = String::from_utf8_lossy(&output.stdout);
    let mut fields = text.split('\0').filter(|s| !s.is_empty());
    let mut files = BTreeSet::new();
    while let Some(field) = fields.next() {
        if base.is_some() {
            files.insert(field.to_owned());
        } else if let Some(path) = field.get(3..) {
            files.insert(path.to_owned());
            if field[..2].contains(['R', 'C']) {
                fields.next();
            }
        }
    }
    Ok(files.into_iter().collect())
}
fn matches(module: &str, domains: &[&str]) -> bool {
    domains
        .iter()
        .any(|p| module == *p || module.strip_prefix(p).is_some_and(|s| s.starts_with("::")))
}
fn analyze(repo: &Path, files: &[String]) -> Result<Value> {
    let reverse = reverse_deps(repo)?;
    let direct = files
        .iter()
        .filter_map(|f| module(f))
        .collect::<BTreeSet<_>>();
    let mut impacted = direct.clone();
    let mut pending: VecDeque<_> = direct.iter().map(|m| (m.clone(), 0)).collect();
    while let Some((m, depth)) = pending.pop_front() {
        if depth == 2 {
            continue;
        }
        for key in std::iter::once(m.as_str()).chain(m.split_once("::").map(|(top, _)| top)) {
            for caller in reverse.get(key).into_iter().flatten() {
                if impacted.insert(caller.clone()) {
                    pending.push_back((caller.clone(), depth + 1));
                }
            }
        }
    }
    let high = impacted
        .iter()
        .filter(|m| matches(m, HIGH))
        .collect::<Vec<_>>();
    let vision = files.iter().any(|f| f.starts_with("rust/vision/"));
    let schema = files
        .iter()
        .any(|f| f.ends_with("schema.sql") || f.ends_with("rust/src/store.rs"));
    let medium = impacted.iter().any(|m| matches(m, L2))
        || files.iter().any(|f| {
            ["rust/tests/", "tests/", "tools/"]
                .iter()
                .any(|p| f.starts_with(p))
        });
    let (risk, tier) = if !high.is_empty() || schema || vision {
        ("high", if schema { "L3" } else { "L2" })
    } else if medium {
        ("medium", "L2")
    } else {
        ("low", "L1")
    };
    Ok(
        json!({"changed_files":files,"direct_rust_modules":direct,"impacted_rust_modules_depth2":impacted,"high_risk_modules":high,"touches_vision":vision,"touches_schema_or_store":schema,"risk_level":risk,"recommended_tier":tier,"independent_agent_review_advised":risk=="high","archmap":archmap()}),
    )
}
#[derive(Parser)]
#[command(
    args_override_self = true,
    name = "impact",
    about = "Analyze changed modules and recommend a verification tier"
)]
struct Options {
    /// Git ref to diff against (defaults to working tree status).
    #[arg(long)]
    base: Option<String>,
    /// Explicit repository-relative paths.
    #[arg(long, num_args=0..)]
    files: Option<Vec<String>>,
    /// Emit JSON for downstream tools.
    #[arg(long)]
    json: bool,
}
pub fn run(args: &[String]) -> Result<i32> {
    let options = match Options::try_parse_from(
        std::iter::once("impact").chain(args.iter().map(String::as_str)),
    ) {
        Ok(options) => options,
        Err(err) => {
            let code = err.exit_code();
            err.print()?;
            return Ok(code);
        }
    };
    let repo = root();
    let files = match options.files {
        Some(explicit) => explicit,
        None => changed(&repo, options.base.as_deref())?,
    };
    let r = analyze(&repo, &files)?;
    if options.json {
        println!("{}", serde_json::to_string_pretty(&r)?);
    } else {
        let list = |name: &str| {
            let s = r[name]
                .as_array()
                .unwrap()
                .iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(", ");
            if s.is_empty() { "(none)".into() } else { s }
        };
        println!(
            "Changed files: {}\nDirect Rust modules: {}\nImpacted modules (<=2 hops): {}\nHigh-risk hits: {}\nRisk level: {} | Recommended tier: {}\nIndependent Agent review advised: {}\nArchMap status: {}",
            files.len(),
            list("direct_rust_modules"),
            r["impacted_rust_modules_depth2"].as_array().unwrap().len(),
            list("high_risk_modules"),
            r["risk_level"].as_str().unwrap(),
            r["recommended_tier"].as_str().unwrap(),
            if r["independent_agent_review_advised"] == true {
                "True"
            } else {
                "False"
            },
            r["archmap"]["mode"].as_str().unwrap()
        );
    }
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn two_dependency_hops_include_high_risk_callers() -> Result<()> {
        let repo = tempfile::tempdir()?;
        let src = repo.path().join("rust/src");
        fs::create_dir_all(src.join("cursor"))?;
        fs::write(src.join("one.rs"), "use crate::start;")?;
        fs::write(src.join("cursor/queue.rs"), "use crate::one;")?;
        fs::write(src.join("three.rs"), "use crate::cursor::queue;")?;
        let report = analyze(repo.path(), &["rust/src/start.rs".into()])?;
        assert_eq!(
            report["impacted_rust_modules_depth2"],
            json!(["cursor::queue", "one", "start"])
        );
        assert_eq!(report["recommended_tier"], "L2");
        assert_eq!(report["risk_level"], "high");
        assert_eq!(
            Options::try_parse_from(["impact", "--files", "--json"])?.files,
            Some(vec![])
        );
        Ok(())
    }
}
