use super::*;
use anyhow::{bail, ensure};
use std::{
    collections::BTreeMap,
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use walkdir::WalkDir;
#[derive(Args)]
pub(super) struct PackageArgs {
    #[arg(long)]
    pub binary: PathBuf,
    #[arg(long)]
    pub out_dir: PathBuf,
    #[arg(long)]
    pub runtime_root: Option<PathBuf>,
    #[arg(long)]
    pub test_report: Option<PathBuf>,
    #[arg(long)]
    pub allow_unverified_dev: bool,
    #[arg(long)]
    pub irreversible_schema: bool,
}
fn slash(p: &Path) -> String {
    p.to_string_lossy().replace('\\', "/")
}
pub(super) fn copy_tree(src: &Path, dst: &Path) -> Result<()> {
    ensure!(src.is_dir(), "目录不存在: {}", src.display());
    fs::create_dir_all(dst)?;
    let real = src.canonicalize()?;
    ensure!(
        !dst.canonicalize()?.starts_with(&real),
        "目标目录位于源目录内"
    );
    for item in WalkDir::new(src).follow_links(false) {
        let entry = item?;
        let target = dst.join(entry.path().strip_prefix(src)?);
        if entry.file_type().is_dir() {
            fs::create_dir_all(&target)?;
        } else if entry.file_type().is_file() {
            fs::copy(entry.path(), &target)?;
        } else {
            bail!("发布目录含链接或特殊文件: {}", entry.path().display());
        }
    }
    Ok(())
}
fn files(root: &Path) -> Result<BTreeMap<String, String>> {
    let mut result = BTreeMap::new();
    for item in WalkDir::new(root).follow_links(false) {
        let e = item?;
        ensure!(
            !e.file_type().is_symlink(),
            "清单含链接: {}",
            e.path().display()
        );
        if e.file_type().is_file() && e.file_name() != "release-manifest.json" {
            result.insert(slash(e.path().strip_prefix(root)?), hash_file(e.path())?);
        }
    }
    Ok(result)
}
fn binary_info(exe: &Path) -> Result<Value> {
    let isolated = tempfile::tempdir()?;
    let mut child = Command::new(exe.canonicalize()?)
        .arg("version")
        .env("ANSWER_AUTOPILOT_HOME", isolated.path())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .stdin(Stdio::null())
        .spawn()?;
    let read = |mut stream: Box<dyn Read + Send>| {
        std::thread::spawn(move || -> std::io::Result<Vec<u8>> {
            let mut b = vec![];
            stream.read_to_end(&mut b)?;
            Ok(b)
        })
    };
    let stdout = read(Box::new(child.stdout.take().unwrap()));
    let stderr = read(Box::new(child.stderr.take().unwrap()));
    let until = Instant::now() + Duration::from_secs(10);
    let status = loop {
        if let Some(s) = child.try_wait()? {
            break s;
        }
        if Instant::now() >= until {
            let _ = child.kill();
            let _ = child.wait();
            bail!("二进制 version 身份校验超时");
        }
        std::thread::sleep(Duration::from_millis(40));
    };
    let out = stdout
        .join()
        .map_err(|_| anyhow::anyhow!("version stdout reader failed"))??;
    let err = stderr
        .join()
        .map_err(|_| anyhow::anyhow!("version stderr reader failed"))??;
    ensure!(
        status.success(),
        "二进制 version 身份校验失败 ({status}): {}",
        String::from_utf8_lossy(&err)
    );
    let v: Value = serde_json::from_slice(&out)?;
    ensure!(
        v["version"].as_str().is_some_and(|s| !s.is_empty())
            && v["git_sha"].as_str().is_some_and(|s| !s.is_empty())
            && v["git_dirty"].is_boolean(),
        "二进制 version 缺少版本身份"
    );
    Ok(v)
}
pub(super) fn version(exe: &Path, repo: &Value) -> Result<Value> {
    let v = binary_info(exe)?;
    ensure!(
        v["version"] == repo["version"]
            && v["git_sha"] == repo["git_sha"]
            && truth(&v["git_dirty"]) == truth(&repo["git_dirty"]),
        "二进制版本身份与当前源码/清单不一致: binary={v}"
    );
    Ok(v)
}
pub(super) fn assemble(a: &PackageArgs, repo: &Value, identity: bool) -> Result<Value> {
    ensure!(
        a.binary.is_file(),
        "二进制文件不存在: {}",
        a.binary.display()
    );
    let dirty = truth(&repo["git_dirty"]);
    ensure!(
        !dirty || a.allow_unverified_dev,
        "工作区存在未提交改动（git_dirty=true），正式发布包必须绑定干净的可复现源码提交"
    );
    if identity && !a.allow_unverified_dev {
        version(&a.binary, repo)?;
    }
    let report = if let Some(p) = &a.test_report {
        let r = read_json(p)?;
        ensure!(
            truth(r.get("automated_passed").unwrap_or(&r["passed"])),
            "质量门禁未通过，拒绝打包: {}",
            p.display()
        );
        if !a.allow_unverified_dev {
            ensure!(
                matches!(r["tier"].as_str(), Some("L2" | "L3"))
                    && r["version"] == repo["version"]
                    && r["git_sha"] == repo["git_sha"]
                    && r["git_dirty"] == false,
                "正式测试报告必须来自此版本、此提交的干净 L2 或 L3 验收"
            );
        }
        Some(
            json!({"path":slash(p),"tier":r["tier"],"verdict":r["verdict"],"automated_passed":true,"full_release_accepted":truth(&r["full_release_accepted"]),"sha256":hash_file(p)?}),
        )
    } else {
        ensure!(
            a.allow_unverified_dev,
            "正式打包必须提供已通过的 --test-report"
        );
        None
    };
    let parent = a
        .out_dir
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    fs::create_dir_all(parent)?;
    let staging = tempfile::Builder::new()
        .prefix(".aa-release-")
        .tempdir_in(parent)?;
    let output = staging.path().join("new");
    fs::create_dir(&output)?;
    let binary = if cfg!(windows)
        || a.binary
            .extension()
            .is_some_and(|s| s.eq_ignore_ascii_case("exe"))
    {
        "AnswerAutopilot.exe"
    } else {
        "AnswerAutopilot"
    };
    fs::copy(&a.binary, output.join(binary))?;
    let repo_root = crate::common::root();
    for rel in ["helpdesk/autopilot", "tools/u2-quota-sync"] {
        copy_tree(&repo_root.join(rel), &output.join("_internal").join(rel))?;
    }
    if let Some(rt) = &a.runtime_root {
        for rel in [
            "opencv_world4130.dll",
            "_internal/onnxruntime/capi/onnxruntime.dll",
            "_internal/onnxruntime/capi/onnxruntime_providers_shared.dll",
            "_internal/rapidocr/models",
            "_internal/helpdesk/autopilot/skills",
        ] {
            let src = rt.join(rel);
            let dst = output.join(rel);
            if src.is_dir() {
                copy_tree(&src, &dst)?;
            } else if src.is_file() {
                fs::create_dir_all(dst.parent().unwrap())?;
                fs::copy(src, dst)?;
            }
        }
    }
    let when = utc_now();
    let sha = repo["git_sha"].as_str().context("git_sha missing")?;
    let rel = repo["version"].as_str().context("version missing")?;
    let tag = if dirty {
        format!("{sha}-dirty")
    } else {
        sha.into()
    };
    let display = repo["display_version"]
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| format!("{rel}+{tag}"));
    fs::write(
        output.join("BUILD.txt"),
        format!("{rel} ({tag}) Rust {when}\n"),
    )?;
    let listing = files(&output)?;
    for p in listing.keys() {
        ensure!(
            ![".py", ".pyc", ".pyd", ".pyw", ".key", ".db", ".log"]
                .iter()
                .any(|ext| p.to_lowercase().ends_with(ext)),
            "发布包中检测到禁止打包文件: {p}"
        );
    }
    let privacy = crate::common::privacy_scan(&output, false)?;
    ensure!(
        privacy["passed"] == true,
        "发布包未通过隐私与密钥门禁: {}",
        privacy["findings"]
    );
    let arch = if cfg!(all(windows, target_arch = "x86_64")) {
        "amd64"
    } else {
        std::env::consts::ARCH
    };
    let m = json!({"manifest_version":1,"version":rel,"display_version":display,"git_sha":sha,"git_dirty":dirty,"build_time":when,"target_platform":format!("{}-{arch}",std::env::consts::OS),"schema_version":1,"config_version":1,"irreversible_schema_migration":a.irreversible_schema,"dev_only":dirty||report.is_none()||a.allow_unverified_dev&&identity,"binary":binary,"binary_sha256":listing[binary],"test_report":report,"file_count":listing.len(),"files":listing});
    write_json(&output.join("release-manifest.json"), &m)?;
    let old = staging.path().join("previous");
    if a.out_dir.exists() {
        ensure!(
            a.out_dir.is_dir() && !a.out_dir.symlink_metadata()?.is_symlink(),
            "输出路径不是普通目录"
        );
        if fs::read_dir(&a.out_dir)?.next().transpose()?.is_some() {
            verify(&a.out_dir).context("非空输出目录须为已有、完整的 Answer Autopilot 发布包")?;
        }
        let dest = a.out_dir.canonicalize()?;
        ensure!(
            dest.parent().is_some()
                && !repo_root.canonicalize()?.starts_with(&dest)
                && !a.binary.canonicalize()?.starts_with(&dest),
            "输出目录包含源文件"
        );
        fs::rename(&a.out_dir, &old)?;
    }
    if let Err(e) = fs::rename(&output, &a.out_dir) {
        if old.exists()
            && let Err(restore) = fs::rename(&old, &a.out_dir)
        {
            let retained = staging.keep();
            bail!(
                "发布包安装失败 {e}；原目录保存在 {}: {restore}",
                retained.display()
            );
        }
        return Err(e.into());
    }
    Ok(m)
}
pub(super) fn verify(dir: &Path) -> Result<Value> {
    let m = read_json(&dir.join("release-manifest.json"))?;
    ensure!(
        m["manifest_version"] == 1
            && matches!(
                m["binary"].as_str(),
                Some("AnswerAutopilot.exe" | "AnswerAutopilot")
            )
            && m["version"].as_str().is_some_and(|s| !s.is_empty())
            && m["git_sha"].as_str().is_some_and(|s| !s.is_empty()),
        "无效的 Answer Autopilot 发布清单"
    );
    let actual = files(dir)?;
    let expected: BTreeMap<String, String> = serde_json::from_value(m["files"].clone())?;
    if actual != expected {
        let missing = expected
            .keys()
            .filter(|k| !actual.contains_key(*k))
            .collect::<Vec<_>>();
        let extra = actual
            .keys()
            .filter(|k| !expected.contains_key(*k))
            .collect::<Vec<_>>();
        let changed = actual
            .keys()
            .filter(|k| expected.get(*k).is_some_and(|v| Some(v) != actual.get(*k)))
            .collect::<Vec<_>>();
        bail!("发布包完整性校验失败: missing={missing:?}, extra={extra:?}, changed={changed:?}");
    }
    let binary = m["binary"].as_str().context("清单缺少 binary")?;
    ensure!(
        Path::new(binary).file_name().is_some_and(|s| s == binary)
            && expected
                .get(binary)
                .is_some_and(|s| m["binary_sha256"] == *s),
        "清单二进制身份不一致"
    );
    Ok(m)
}
pub(super) fn backup(home: &Path, install: &Path, root: &Path) -> Result<Value> {
    fs::create_dir_all(root)?;
    let basename = format!("backup-{}", stamp());
    let mut counter = 0;
    let dest = loop {
        let p = root.join(if counter == 0 {
            basename.clone()
        } else {
            format!("{basename}-{counter}")
        });
        match fs::create_dir(&p) {
            Ok(()) => break p,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => counter += 1,
            Err(e) => return Err(e.into()),
        }
    };
    let src = home.join("autopilot.db");
    let dbfile = dest.join("autopilot.db");
    let db = src
        .is_file()
        .then(|| database::backup_db(&src, &dbfile))
        .transpose()?;
    let cfg = home.join("config.json");
    let cfg_sha = if cfg.is_file() {
        let p = dest.join("config.json");
        fs::copy(cfg, &p)?;
        Some(hash_file(&p)?)
    } else {
        None
    };
    let tree = dest.join("install");
    if install.is_dir() {
        copy_tree(install, &tree)?;
    }
    let info = json!({"created_at":utc_now(),"home":home,"install_dir":install,"db_backup":db.as_ref().map(|_|&dbfile),"db_sha256":db,"config_sha256":cfg_sha,"install_backup":tree.is_dir().then_some(&tree),"schema_version":1});
    write_json(&dest.join("backup-meta.json"), &info)?;
    Ok(info)
}
pub(super) fn backup_install(dir: &Path) -> PathBuf {
    let nested = dir.join("install");
    if nested.is_dir() && dir.join("backup-meta.json").is_file() {
        nested
    } else {
        dir.into()
    }
}

// Older installations wrote only "<short sha> Rust <time>". Bind it to the binary
// actually residing beside BUILD.txt before accepting that snapshot as a rollback source.
pub(super) fn rollback_identity(source: &Path) -> Result<Value> {
    if source.join("release-manifest.json").is_file() {
        let m = verify(source)?;
        version(&source.join(m["binary"].as_str().unwrap()), &m)?;
        return Ok(m);
    }
    let build = fs::read_to_string(source.join("BUILD.txt"))
        .context("回滚源缺少正式清单或旧版 BUILD.txt")?;
    let (head, when) = build
        .trim()
        .split_once(" Rust ")
        .context("无法识别旧版 BUILD.txt")?;
    chrono::DateTime::parse_from_rfc3339(when)?;
    let (v, tag) = if let Some((v, tag)) = head.split_once(" (") {
        (
            Some(v),
            tag.strip_suffix(')').context("BUILD.txt 版本格式错误")?,
        )
    } else {
        (None, head)
    };
    let sha = tag.strip_suffix("-dirty").unwrap_or(tag);
    ensure!(
        (7..=40).contains(&sha.len()) && sha.bytes().all(|b| b.is_ascii_hexdigit()),
        "旧版 BUILD.txt 缺少可验证的提交号"
    );
    let exe = if source.join("AnswerAutopilot.exe").is_file() {
        "AnswerAutopilot.exe"
    } else {
        "AnswerAutopilot"
    };
    let info = binary_info(&source.join(exe))?;
    ensure!(
        info["git_sha"].as_str().unwrap().starts_with(sha)
            && v.is_none_or(|v| info["version"] == v)
            && (!tag.ends_with("-dirty") || info["git_dirty"] == true),
        "回滚源 BUILD.txt 与二进制身份不一致"
    );
    Ok(
        json!({"binary":exe,"version":info["version"],"git_sha":info["git_sha"],"git_dirty":info["git_dirty"],"schema_version":info.get("schema_version").cloned().unwrap_or(json!(1))}),
    )
}
