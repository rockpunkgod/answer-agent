use super::{Control, host::command_output, log::Log, supervisor::event};
use crate::{
    config::{Settings, truthy},
    cursor::ledger::kv,
};
use chrono::{Local, Utc};
use regex::Regex;
use reqwest::{Url, blocking::Client};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
#[cfg(windows)]
use std::os::windows::{ffi::OsStringExt, process::CommandExt};
use std::{
    collections::{BTreeSet, HashMap},
    env,
    ffi::{OsStr, OsString},
    fs::{self, OpenOptions},
    io::Write,
    net::{TcpStream, ToSocketAddrs},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{Arc, LazyLock},
    thread::{self, JoinHandle},
    time::Duration,
};
static SCRIPT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"(?i)-File\s+(?:"([^"]+\.ps1)"|(\S+\.ps1))"#).unwrap());
#[derive(Clone)]
pub struct Dependency {
    pub name: &'static str,
    pub label: &'static str,
    host: String,
    port: u16,
}
fn search() -> Dependency {
    Dependency {
        name: "search",
        label: "搜题服务",
        host: "127.0.0.1".into(),
        port: 8080,
    }
}
fn ollama(s: &Settings) -> Option<Dependency> {
    let endpoint = s.values["local_model_url"]
        .as_str()
        .unwrap_or("http://127.0.0.1:11434");
    let url = Url::parse(endpoint).ok()?;
    let host = url.host_str()?;
    if !matches!(host, "127.0.0.1" | "localhost") {
        return None;
    }
    Some(Dependency {
        name: "ollama",
        label: "本地模型服务（Ollama）",
        host: host.into(),
        port: url.port().unwrap_or(11434),
    })
}
pub trait Actions {
    fn check(&mut self, dep: &Dependency) -> String;
    fn learn(&mut self, dep: &Dependency, db: &Connection, now: f64) -> Result<(), String>;
    fn terminate_hung(&mut self, dep: &Dependency) -> Result<(), String>;
    fn launch(
        &mut self,
        dep: &Dependency,
        s: &Settings,
        db: &Connection,
    ) -> Result<(String, u32), String>;
}
#[derive(Default)]
struct Watch {
    seen_ok: bool,
    hung: usize,
    starts: Vec<f64>,
    started_at: f64,
    reported: bool,
    other: bool,
}
#[derive(Default)]
pub struct Keeper {
    states: HashMap<String, Watch>,
}
impl Keeper {
    pub fn tick(
        &mut self,
        s: &Settings,
        db: &Connection,
        now: f64,
        runtime: &mut dyn Actions,
    ) -> Result<(), String> {
        if !truthy(&s.values["keep_services"]) {
            return Ok(());
        }
        let mut deps = vec![];
        if truthy(&s.values["zyb_enabled"]) {
            deps.push(search())
        }
        if (truthy(&s.values["local_intent_enabled"])
            || truthy(&s.values["semantic_review_enabled"]))
            && let Some(o) = ollama(s)
        {
            deps.push(o)
        }
        for dep in deps {
            self.one(&dep, s, db, now, runtime)?
        }
        Ok(())
    }
    fn one(
        &mut self,
        d: &Dependency,
        s: &Settings,
        db: &Connection,
        now: f64,
        a: &mut dyn Actions,
    ) -> Result<(), String> {
        let state = self.states.entry(d.name.into()).or_default();
        let status = a.check(d);
        let label = d.label;
        let record = |level: &str, text: &str| event(db, level, text).map_err(|e| e.to_string());
        if status == "ok" {
            if state.reported {
                record("INFO", &format!("{label}恢复正常"))?
            }
            state.seen_ok = true;
            state.hung = 0;
            state.starts.clear();
            state.reported = false;
            if let Err(e) = a.learn(d, db, now) {
                Log::new(&s.home).write(
                    "WARNING",
                    "keeper",
                    &format!("keeper: learning {}: {e}", d.name),
                )
            }
            return Ok(());
        }
        if status == "other" {
            if !state.other {
                state.other = true;
                record(
                    "WARN",
                    &format!("{label}的端口上是别的程序（健康检查对不上），没有去动它"),
                )?
            }
            return Ok(());
        }
        state.other = false;
        if now - state.started_at < 25. {
            return Ok(());
        }
        state.starts.retain(|t| now - *t < 600.);
        if state.reported && state.starts.last().is_some_and(|t| now - *t < 300.) {
            return Ok(());
        }
        let reason = if status == "hung" {
            state.hung += 1;
            if state.hung < 3 {
                return Ok(());
            }
            a.terminate_hung(d)?;
            Some(format!(
                "{label}有 3 次检查没有响应（端口开着），已强制重启"
            ))
        } else if state.seen_ok {
            Some(format!("{label}停了（端口没人监听），已自动重启"))
        } else {
            None
        };
        state.hung = 0;
        let launched = a.launch(d, s, db);
        state.started_at = now;
        state.starts.push(now);
        if let Ok((_, pid)) = &launched {
            match reason {
                Some(r) => record("WARN", &format!("{r}（PID {pid}）"))?,
                None => record("INFO", &format!("{label}没在运行，已启动（PID {pid}）"))?,
            }
        }
        if (launched.is_err() || state.starts.len() > 3) && !state.reported {
            state.reported = true;
            let text = match launched {
                Ok((cmd, _)) => format!("启动后检查仍是“{status}”；启动命令：{cmd}"),
                Err(e) => e,
            };
            let path = s.home.join(format!("{}-service.log", d.name));
            record(
                "ERROR",
                &format!(
                    "{label}自动重启 {} 次仍起不来：{text}；日志：{}。之后每 5 分钟再试",
                    state.starts.len(),
                    path.display()
                ),
            )?
        }
        Ok(())
    }
}
struct Windows;
fn powershell(script: &str, key: &str, value: &str) -> Result<String, String> {
    let mut c = Command::new("powershell");
    let text = format!("[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); {script}");
    c.args(["-NoProfile", "-NonInteractive", "-Command", &text])
        .env(key, value)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    c.creation_flags(windows_sys::Win32::System::Threading::CREATE_NO_WINDOW);
    command_output(&mut c, "本机服务状态读取超时").map_err(|e| e.message)
}
fn processes(pattern: &str) -> Vec<(u32, u32, String)> {
    powershell(r#"Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match $env:AP_PATTERN } | ForEach-Object { Write-Output ($_.ProcessId.ToString() + [char]9 + $_.ParentProcessId.ToString() + [char]9 + $_.CommandLine) }"#,"AP_PATTERN",pattern).unwrap_or_default().lines().filter_map(|l|{
        let mut p=l.splitn(3,'\t');let id=p.next()?.parse().ok()?;let parent=p.next()?.parse().ok()?;let cmd=p.next()?;(!cmd.contains("Get-CimInstance")).then(||(id,parent,cmd.into()))
    }).collect()
}
fn owner(port: u16) -> Option<(u32, String)> {
    let out=powershell(r#"$c=Get-NetTCPConnection -LocalPort $env:AP_PORT -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; if ($c) {$p=Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue; Write-Output ($c.OwningProcess.ToString() + ' ' + $p.ProcessName)}"#,"AP_PORT",&port.to_string()).ok()?;
    let (pid, name) = out.trim().split_once(' ')?;
    Some((pid.parse().ok()?, name.to_lowercase()))
}
fn pattern(d: &Dependency) -> &str {
    if d.name == "search" {
        "zyb_search_api"
    } else {
        r#"ollama(\.exe)?"?\s+serve"#
    }
}
fn quote(s: &str) -> String {
    if s.is_empty() {
        return "\"\"".into();
    }
    let need = s.contains([' ', '\t']);
    let mut out = String::new();
    if need {
        out.push('"')
    }
    let mut bs = 0;
    for c in s.chars() {
        if c == '\\' {
            bs += 1;
            continue;
        }
        out.push_str(&"\\".repeat(if c == '"' { bs * 2 + 1 } else { bs }));
        out.push(c);
        bs = 0;
    }
    out.push_str(&"\\".repeat(if need { bs * 2 } else { bs }));
    if need {
        out.push('"')
    }
    out
}
fn argv(s: &str) -> Result<Vec<OsString>, String> {
    #[cfg(windows)]
    {
        use windows_sys::Win32::{Foundation::LocalFree, UI::Shell::CommandLineToArgvW};
        let raw = super::host::wide(OsStr::new(s));
        let mut len = 0;
        let args = unsafe { CommandLineToArgvW(raw.as_ptr(), &mut len) };
        if args.is_null() {
            return Err(std::io::Error::last_os_error().to_string());
        }
        let mut out = vec![];
        for i in 0..len as usize {
            unsafe {
                let arg = *args.add(i);
                let mut n = 0;
                while *arg.add(n) != 0 {
                    n += 1
                }
                out.push(OsString::from_wide(std::slice::from_raw_parts(arg, n)));
            }
        }
        unsafe {
            LocalFree(args.cast());
        }
        Ok(out)
    }
    #[cfg(not(windows))]
    {
        Ok(s.split_whitespace().map(OsString::from).collect())
    }
}
fn script_command(path: &str) -> String {
    format!(
        "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File {}",
        quote(path)
    )
}
fn search_python() -> Option<PathBuf> {
    let mut candidates = vec![];
    let dirs = env::var_os("PATH").unwrap_or_default();
    for exe in ["pythonw.exe", "python.exe", "python3.exe"] {
        if let Some(dir) = env::split_paths(&dirs).find(|d| d.join(exe).is_file()) {
            candidates.push(dir.join("pythonw.exe"))
        }
    }
    let appdata =
        PathBuf::from(env::var_os("LOCALAPPDATA").unwrap_or_default()).join("Programs/Python");
    for root in [
        appdata,
        PathBuf::from(r"C:\"),
        PathBuf::from(r"C:\Program Files"),
    ] {
        let mut py: Vec<_> = fs::read_dir(root)
            .into_iter()
            .flatten()
            .flatten()
            .map(|e| e.path())
            .filter(|p| {
                p.file_name()
                    .is_some_and(|n| n.to_string_lossy().to_lowercase().starts_with("python3"))
            })
            .collect();
        py.sort_by(|a, b| b.cmp(a));
        candidates.extend(py.into_iter().map(|p| p.join("pythonw.exe")));
    }
    candidates.into_iter().find(|p| {
        p.is_file()
            && p.parent().is_some_and(|d| {
                d.join("Lib/site-packages/zyb_search_api/__init__.py")
                    .is_file()
            })
    })
}
fn launch_line(d: &Dependency, s: &Settings, db: &Connection) -> Result<String, String> {
    let custom = s.values[if d.name == "search" {
        "zyb_service_command"
    } else {
        "local_model_start_command"
    }]
    .as_str()
    .unwrap_or("")
    .trim();
    if d.name == "search" {
        if !custom.is_empty() {
            return Ok(custom.into());
        }
        return search_python().map(|p|format!("{} -m zyb_search_api --host 127.0.0.1 --port 8080",quote(&p.to_string_lossy()))).ok_or_else(||"RuntimeError: 没找到装了 zyb_search_api 的 Python（pip install 后重试，或在设置里填搜题服务启动命令）".into());
    }
    let learned = kv(db, "keeper:ollama_command")
        .map_err(|e| e.to_string())?
        .and_then(|v| v.as_str().map(str::to_owned));
    for line in [Some(custom.to_owned()), learned]
        .into_iter()
        .flatten()
        .filter(|l| !l.trim().is_empty())
    {
        if argv(&line)?
            .first()
            .and_then(|s| Path::new(s).file_stem())
            .is_some_and(|s| s.eq_ignore_ascii_case("ollama"))
        {
            continue;
        }
        return Ok(line);
    }
    Err(
        "RuntimeError: 没有可用的 Ollama 启动脚本，请在设置里填写保留模型目录的 DeepTutor 启动命令"
            .into(),
    )
}
impl Actions for Windows {
    fn check(&mut self, d: &Dependency) -> String {
        let path = if d.name == "search" {
            "healthz"
        } else {
            "api/tags"
        };
        let url = format!("http://{}:{}/{path}", d.host, d.port);
        let payload = Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(10))
            .build()
            .ok()
            .and_then(|c| {
                c.get(url)
                    .send()
                    .and_then(|r| r.error_for_status())
                    .and_then(|r| r.bytes())
                    .ok()
            })
            .and_then(|b| serde_json::from_slice::<Value>(&b).ok());
        if let Some(v) = payload {
            return if (d.name == "search" && v["status"] == "ok")
                || (d.name == "ollama" && v.get("models").is_some())
            {
                "ok"
            } else {
                "other"
            }
            .into();
        }
        if (d.host.as_str(), d.port)
            .to_socket_addrs()
            .ok()
            .into_iter()
            .flatten()
            .any(|p| TcpStream::connect_timeout(&p, Duration::from_secs(1)).is_ok())
        {
            "hung"
        } else {
            "down"
        }
        .into()
    }
    fn learn(&mut self, d: &Dependency, db: &Connection, now: f64) -> Result<(), String> {
        if d.name != "ollama"
            || kv(db, "keeper:ollama_learned_at")
                .map_err(|e| e.to_string())?
                .and_then(|v| v.as_f64())
                .unwrap_or(0.)
                > now - 3600.
        {
            return Ok(());
        }
        let put = |k: &str, v: Value| {
            db.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",params![k,v.to_string()]).map_err(|e|e.to_string())
        };
        put("keeper:ollama_learned_at", json!(now))?;
        if let Some((_, parent, _)) = processes(pattern(d)).first()
            && let Some((_, _, cmd)) = processes(r"-File\s+.*\.ps1")
                .iter()
                .find(|(p, _, _)| p == parent)
            && let Some(cap) = SCRIPT.captures(cmd)
        {
            let file = cap.get(1).or_else(|| cap.get(2)).unwrap().as_str();
            put("keeper:ollama_command", json!(script_command(file)))?;
        }
        Ok(())
    }
    fn terminate_hung(&mut self, d: &Dependency) -> Result<(), String> {
        let mut pids: BTreeSet<_> = processes(pattern(d)).iter().map(|r| r.0).collect();
        if let Some((pid, name)) = owner(d.port)
            && ((d.name == "search" && ["python", "pythonw", "python3"].contains(&name.as_str()))
                || (d.name == "ollama" && name == "ollama"))
        {
            pids.insert(pid);
        }
        for pid in pids {
            let mut cmd = Command::new("taskkill");
            cmd.args(["/F", "/T", "/PID", &pid.to_string()])
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            #[cfg(windows)]
            cmd.creation_flags(windows_sys::Win32::System::Threading::CREATE_NO_WINDOW);
            let _ = command_output(&mut cmd, "外部服务退出超时");
        }
        Ok(())
    }
    fn launch(
        &mut self,
        d: &Dependency,
        s: &Settings,
        db: &Connection,
    ) -> Result<(String, u32), String> {
        let line = launch_line(d, s, db)?;
        let parts = argv(&line)?;
        let first = parts.first().ok_or("启动命令为空")?;
        let path = s.home.join(format!("{}-service.log", d.name));
        let truncate = fs::metadata(&path).is_ok_and(|f| f.len() > 5_000_000);
        if truncate {
            fs::write(&path, b"").map_err(|e| e.to_string())?
        }
        let mut log = OpenOptions::new()
            .append(true)
            .create(true)
            .open(path)
            .map_err(|e| e.to_string())?;
        writeln!(
            log,
            "\n==== {} start: {line}",
            Local::now().format("%Y-%m-%d %H:%M:%S")
        )
        .map_err(|e| e.to_string())?;
        let mut cmd = Command::new(first);
        cmd.args(&parts[1..])
            .current_dir(&s.home)
            .stdin(Stdio::null())
            .stdout(log.try_clone().map_err(|e| e.to_string())?)
            .stderr(log);
        for (key, _) in env::vars_os() {
            if ["http_proxy", "https_proxy", "all_proxy", "no_proxy"]
                .contains(&key.to_string_lossy().to_ascii_lowercase().as_str())
            {
                cmd.env_remove(key);
            }
        }
        #[cfg(windows)]
        {
            use windows_sys::Win32::System::Threading::{
                CREATE_BREAKAWAY_FROM_JOB, CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW,
            };
            let flags = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW;
            cmd.creation_flags(flags | CREATE_BREAKAWAY_FROM_JOB);
            if let Ok(c) = cmd.spawn() {
                return Ok((line, c.id()));
            }
            cmd.creation_flags(flags);
        }
        cmd.spawn()
            .map(|p| (line, p.id()))
            .map_err(|e| format!("OSError: {e}"))
    }
}
pub(super) fn start(s: &Settings, control: Arc<Control>) -> Result<JoinHandle<()>, String> {
    let home = s.home.clone();
    let db = Connection::open(home.join("autopilot.db")).map_err(|e| e.to_string())?;
    db.busy_timeout(Duration::from_secs(30))
        .map_err(|e| e.to_string())?;
    thread::Builder::new()
        .name("keeper".into())
        .spawn(move || {
            let mut k = Keeper::default();
            let log = Log::new(&home);
            while !control.wait_for_stop(Duration::from_secs(30)) {
                if let Err(e) = k.tick(
                    &Settings::load(&home),
                    &db,
                    Utc::now().timestamp_micros() as f64 / 1e6,
                    &mut Windows,
                ) {
                    log.write("WARNING", "keeper", &format!("keeper: {e}"))
                }
            }
        })
        .map_err(|e| e.to_string())
}
