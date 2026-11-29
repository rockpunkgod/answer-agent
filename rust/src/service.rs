//! Local workbench service and the Windows desktop entry point.
pub mod archive;
pub(crate) mod health;
mod host;
mod integrations;
pub mod keeper;
pub mod log;
pub mod mail;
mod phone;
pub mod probes;
pub mod question_review;
#[cfg(windows)]
pub mod screen;
pub use integrations::{Production, bundle_dir};
mod supervisor;

use crate::{
    config::Settings,
    history_api::ApiError,
    overview::Runtime,
    workbench_router::{
        Host, Reply, Workbench,
        http::{LocalRequest, dispatch},
    },
};
use chrono::{Local, SecondsFormat, Utc};
use sha1::{Digest, Sha1};
use std::{
    path::Path,
    sync::{
        Arc, Mutex,
        atomic::{AtomicU64, Ordering},
    },
    thread::{self, JoinHandle},
    time::Duration,
};
pub use supervisor::Control;
use tiny_http::{Header, Request, Response, Server, StatusCode};

pub fn ocr_files(executable:&Path)->(std::path::PathBuf,std::path::PathBuf){
    let root=executable.parent().unwrap_or_else(||Path::new("."));
    let internal=resource_root(root).join("_internal");
    (internal.join("onnxruntime/capi/onnxruntime.dll"),internal.join("rapidocr/models"))
}

fn resource_root(root: &Path) -> &Path {
    if root.file_name().is_some_and(|name| name.eq_ignore_ascii_case("rust"))
        && let Some(parent) = root.parent()
        && parent.join("_internal/helpdesk/autopilot/verified_papers.json").is_file() {
        return parent;
    }
    root
}

/// A service owns one workbench, one supervisor, and the background integrations sharing its stop signal.
pub trait Integrations: Send + Sync {
    fn host(&self) -> Box<dyn Host + Send>;
    fn start(
        &self,
        settings: &Settings,
        control: Arc<Control>,
    ) -> Result<Vec<JoinHandle<()>>, String>;
}

#[cfg(windows)]
pub struct InstanceGuard(windows_sys::Win32::Foundation::HANDLE);
#[cfg(windows)]
impl Drop for InstanceGuard {
    fn drop(&mut self) {
        unsafe { windows_sys::Win32::Foundation::CloseHandle(self.0) };
    }
}
#[cfg(not(windows))]
pub struct InstanceGuard(std::fs::File);

pub fn single_instance(role: &str, home: &Path) -> Result<Option<InstanceGuard>, String> {
    let path = home.components().collect::<std::path::PathBuf>();
    let hash = format!(
        "{:x}",
        Sha1::digest(path.to_string_lossy().to_lowercase().as_bytes())
    );
    #[cfg(windows)]
    {
        use windows_sys::Win32::{
            Foundation::{ERROR_ALREADY_EXISTS, GetLastError},
            System::Threading::CreateMutexW,
        };
        let identity = host::wide(std::ffi::OsStr::new(&format!(
            "Local\\AnswerAutopilot-{role}-{}",
            &hash[..12]
        )));
        let raw = unsafe { CreateMutexW(std::ptr::null(), 0, identity.as_ptr()) };
        let last = unsafe { GetLastError() };
        if raw.is_null() {
            return Err(std::io::Error::from_raw_os_error(last as i32).to_string());
        }
        let guard = InstanceGuard(raw);
        Ok((last != ERROR_ALREADY_EXISTS).then_some(guard))
    }
    #[cfg(not(windows))]
    {
        let path = home.join(format!("answer-autopilot-{role}-{}.lock", &hash[..12]));
        let f = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(path)
            .map_err(|e| e.to_string())?;
        match f.try_lock() {
            Ok(()) => Ok(Some(InstanceGuard(f))),
            Err(std::fs::TryLockError::WouldBlock) => Ok(None),
            Err(e) => Err(e.to_string()),
        }
    }
}
fn port(settings: &Settings) -> Result<u16, String> {
    settings
        .values
        .get("web_port")
        .and_then(|n| n.as_u64())
        .and_then(|n| u16::try_from(n).ok())
        .ok_or_else(|| "工作台端口无效".into())
}
fn service_alive(client: &reqwest::blocking::Client, port: u16) -> bool {
    client
        .get(format!("http://127.0.0.1:{port}/api/overview"))
        .send()
        .is_ok_and(|r| r.status().as_u16() == 200)
}
pub fn open(home: &Path, executable: &Path, background: bool) -> Result<i32, String> {
    std::fs::create_dir_all(home).map_err(|e| e.to_string())?;
    let port = port(&Settings::load(home))?;
    let client = reqwest::blocking::Client::builder()
        .timeout(Duration::from_secs(1))
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|e| e.to_string())?;
    if !service_alive(&client, port) {
        supervisor::command(executable, home, "service", true)
            .spawn()
            .map_err(|e| e.to_string())?;
        for _ in 0..60 {
            if service_alive(&client, port) {
                break;
            }
            thread::sleep(Duration::from_millis(500));
        }
    }
    if !background {
        host::open_window(home, port)?
    }
    Ok(0)
}
#[derive(Default)]
struct Shared {
    generation: AtomicU64,
    settings_writer: Mutex<()>,
    health: Arc<Mutex<health::Cache>>,
    balances: Arc<Mutex<crate::balance::Cache>>,
}
struct LocalSession {
    app: Workbench,
    generation: u64,
    port: u16,
    started: String,
}
impl LocalSession {
    fn respond(
        &mut self,
        mut req: Request,
        shared: &Shared,
        control: &Arc<Control>,
        exe: &Path,
        extension: &mut dyn Host,
        phone: bool,
    ) {
        let target = req.url().to_owned();
        let method = req.method().as_str().to_owned();
        let headers: Vec<_> = req
            .headers()
            .iter()
            .map(|h| (h.field.as_str().to_string(), h.value.to_string()))
            .collect();
        let request = LocalRequest {
            port: self.port,
            method: &method,
            target: &target,
            headers: headers
                .iter()
                .map(|(k, v)| (k.as_str(), v.as_str()))
                .collect(),
        };
        let route = target.split('?').next().unwrap_or("");
        let config_write = method == "POST"
            && matches!(
                route,
                "/api/settings" | "/api/group/add" | "/api/group/remove"
            );
        let gate = config_write.then(|| shared.settings_writer.lock().unwrap());
        let result = (|| {
            let latest = shared.generation.load(Ordering::Acquire);
            if latest != self.generation {
                self.app.reload()?;
                self.generation = latest;
            }
            let (alive, restarts) = control.worker();
            let health = if route == "/api/overview"
                || (method == "POST" && (route == "/api/pause" || route.starts_with("/api/group/")))
            {
                health::Cache::snapshot(&shared.health, &self.app.settings)
            } else {
                serde_json::Value::Null
            };
            let rt = Runtime {
                moment: Utc::now(),
                pid: std::process::id(),
                started_at: &self.started,
                worker_alive: alive,
                worker_restarts: restarts,
                health: &health,
            };
            let mut host = host::SystemHost {
                executable: exe,
                control,
                upstream: extension,
            };
            let response = if phone {
                crate::workbench_router::lan::dispatch(
                    &mut self.app,
                    &request,
                    req.as_reader(),
                    &rt,
                    &mut host,
                )?
            } else {
                dispatch(&mut self.app, &request, req.as_reader(), &rt, &mut host)?.into()
            };
            if config_write && response.reply.status == 200 {
                self.generation = shared.generation.fetch_add(1, Ordering::AcqRel) + 1;
            }
            Ok::<_, ApiError>(response)
        })();
        drop(gate);
        let result = result.unwrap_or_else(|e| Reply::error(e).into());
        let reply = result.reply;
        let mut response = Response::from_data(reply.bytes)
            .with_status_code(StatusCode(reply.status))
            .with_chunked_threshold(usize::MAX);
        if reply.status != 302 {
            for (k, v) in request.response_headers(reply.mime) {
                if !phone || !k.starts_with("Access-Control-") {
                    response.add_header(Header::from_bytes(k, v).expect("static response header"));
                }
            }
        }
        for (k, v) in result.headers {
            response.add_header(
                Header::from_bytes(k, v.as_bytes()).expect("generated ASCII response header"),
            );
        }
        let _ = req.respond(response);
    }
}
pub fn run(
    home: &Path,
    executable: &Path,
    bundle: &Path,
    integrations: Arc<dyn Integrations>,
) -> Result<i32, String> {
    run_with_phone_bind(
        home,
        executable,
        bundle,
        integrations,
        std::net::Ipv4Addr::UNSPECIFIED,
    )
}
pub fn run_with_phone_bind(
    home: &Path,
    executable: &Path,
    bundle: &Path,
    integrations: Arc<dyn Integrations>,
    phone_bind: std::net::Ipv4Addr,
) -> Result<i32, String> {
    std::fs::create_dir_all(home).map_err(|e| e.to_string())?;
    let Some(_guard) = single_instance("service", home)? else {
        return Ok(0);
    };
    let settings = Settings::load(home);
    let port = port(&settings)?;
    let mut listener = None;
    for i in 0..30 {
        match Server::http(("127.0.0.1", port)) {
            Ok(s) => {
                listener = Some(Arc::new(s));
                break;
            }
            Err(_) if i == 29 => return Ok(1),
            Err(_) => thread::sleep(Duration::from_secs(2)),
        }
    }
    let server = listener.ok_or("工作台监听失败")?;
    let shared = Arc::new(Shared::default());
    let control = Arc::new(Control::default());
    let started = Local::now().to_rfc3339_opts(SecondsFormat::Secs, false);
    // Each request worker owns its SQLite connections; a slow provider or desktop call leaves the UI available.
    let mut sessions = Vec::new();
    for _ in 0..6 {
        let mut app = Workbench::open(home, bundle).map_err(|e| e.message)?;
        app.use_shared_balances(Arc::clone(&shared.balances));
        sessions.push(LocalSession {
            app,
            port,
            started: started.clone(),
            generation: 0,
        });
    }
    let db = rusqlite::Connection::open(home.join("autopilot.db")).map_err(|e| e.to_string())?;
    db.busy_timeout(Duration::from_secs(30))
        .map_err(|e| e.to_string())?;
    let log = Arc::new(log::Log::new(home));
    let supervisor = supervisor::start(executable, home, &control, Arc::clone(&log))?;
    let mut threads = Vec::new();
    let served = (|| {
        threads.extend(integrations.start(&settings, Arc::clone(&control))?);
        threads.push(phone::start(
            home,
            bundle,
            executable,
            &started,
            phone_bind,
            &control,
            &shared,
            &integrations,
        )?);
        log.write(
            "INFO",
            "MainThread",
            &format!("service: UI on http://127.0.0.1:{port}/"),
        );
        supervisor::event(&db, "INFO", "后台服务已启动").map_err(|e| e.to_string())?;
        for mut session in sessions {
            let signal = Arc::clone(&control);
            let server = Arc::clone(&server);
            let shared = Arc::clone(&shared);
            let mut host = integrations.host();
            let exe = executable.to_owned();
            let t = thread::Builder::new()
                .name("workbench-http".into())
                .spawn(move || {
                    while !signal.stopping() {
                        match server.recv_timeout(Duration::from_millis(200)) {
                            Ok(Some(request)) => session.respond(
                                request,
                                &shared,
                                &signal,
                                &exe,
                                host.as_mut(),
                                false,
                            ),
                            Ok(None) => {}
                            Err(_) => {
                                signal.stop();
                                break;
                            }
                        }
                    }
                })
                .map_err(|e| e.to_string())?;
            threads.push(t);
        }
        while !control.wait_for_stop(Duration::from_secs(60)) {}
        Ok::<_, String>(())
    })();
    control.stop();
    let _ = supervisor.join();
    for t in threads {
        let _ = t.join();
    }
    supervisor::event(&db, "INFO", "后台服务已停止").map_err(|e| e.to_string())?;
    served.map(|_| 0)
}
