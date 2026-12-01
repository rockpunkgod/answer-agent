use super::{Control, Integrations, LocalSession, Shared, supervisor::event};
use crate::{
    config::{Settings, truthy},
    settings_view,
    workbench_router::Workbench,
};
use rusqlite::Connection;
use std::{
    net::Ipv4Addr,
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread::{self, JoinHandle},
    time::Duration,
};
use tiny_http::Server;

struct Listener {
    port: u16,
    closed: Arc<AtomicBool>,
    workers: Vec<JoinHandle<()>>,
}
impl Drop for Listener {
    fn drop(&mut self) {
        self.closed.store(true, Ordering::Release);
        for handle in self.workers.drain(..) {
            let _ = handle.join();
        }
    }
}
#[allow(clippy::too_many_arguments)]
pub(super) fn start(
    home: &Path,
    bundle: &Path,
    exe: &Path,
    started: &str,
    bind: Ipv4Addr,
    control: &Arc<Control>,
    shared: &Arc<Shared>,
    integrations: &Arc<dyn Integrations>,
) -> Result<JoinHandle<()>, String> {
    let (home, bundle, exe, started) = (
        home.to_owned(),
        bundle.to_owned(),
        exe.to_owned(),
        started.to_owned(),
    );
    let (control, shared, integrations) = (control.clone(), shared.clone(), integrations.clone());
    let db = Connection::open(home.join("autopilot.db")).map_err(|e| e.to_string())?;
    db.busy_timeout(Duration::from_secs(30))
        .map_err(|e| e.to_string())?;
    thread::Builder::new()
        .name("remote-listener".into())
        .spawn(move || {
            let mut active: Option<Listener> = None;
            let mut failed = None;
            let log = super::log::Log::new(&home);
            let record = |level: &str, txt: &str| {
                if let Err(e) = event(&db, level, txt) {
                    log.write(
                        "WARNING",
                        "remote-listener",
                        &format!("remote listener: {e}"),
                    );
                }
            };
            while !control.wait_for_stop(Duration::from_secs(3)) {
                let cfg = Settings::load(&home);
                let port = cfg.values["remote_port"]
                    .as_u64()
                    .and_then(|n| u16::try_from(n).ok())
                    .unwrap_or(0);
                let wanted = truthy(&cfg.values["remote_enabled"]) && port != 0;
                if active.as_ref().is_some_and(|s| !wanted || s.port != port) {
                    drop(active.take());
                    record(
                        "INFO",
                        if wanted {
                            "手机访问端口已更换"
                        } else {
                            "手机访问已关闭"
                        },
                    );
                }
                if !wanted || active.is_some() {
                    continue;
                }
                let server = match Server::http((bind, port)) {
                    Ok(v) => Arc::new(v),
                    Err(e) => {
                        if failed != Some(port) {
                            failed = Some(port);
                            record(
                                "WARN",
                                &format!("手机访问没能打开端口 {port}：{e}，稍后重试"),
                            )
                        }
                        continue;
                    }
                };
                let mut listener = Listener {
                    port,
                    closed: Arc::new(AtomicBool::new(false)),
                    workers: vec![],
                };
                let init = (|| {
                    for _ in 0..4 {
                        let mut app = Workbench::open(&home, &bundle).map_err(|e| e.message)?;
                        app.use_shared_balances(shared.balances.clone());
                        let mut session = LocalSession {
                            app,
                            generation: shared.generation.load(Ordering::Acquire),
                            port,
                            started: started.clone(),
                        };
                        let signal = control.clone();
                        let closed = listener.closed.clone();
                        let server = server.clone();
                        let shared = shared.clone();
                        let exe = exe.clone();
                        let mut host = integrations.host();
                        listener.workers.push(
                            thread::Builder::new()
                                .name("remote-http".into())
                                .spawn(move || {
                                    while !signal.stopping() && !closed.load(Ordering::Acquire) {
                                        match server.recv_timeout(Duration::from_millis(200)) {
                                            Ok(Some(req)) => session.respond(
                                                req,
                                                &shared,
                                                &signal,
                                                &exe,
                                                host.as_mut(),
                                                true,
                                            ),
                                            Ok(None) => {}
                                            Err(_) => break,
                                        }
                                    }
                                })
                                .map_err(|e| e.to_string())?,
                        );
                    }
                    Ok::<(), String>(())
                })();
                if let Err(e) = init {
                    record(
                        "WARN",
                        &format!("手机访问没能打开端口 {port}：{e}，稍后重试"),
                    );
                    continue;
                }
                active = Some(listener);
                failed = None;
                let mut locations = settings_view::adapters()
                    .into_iter()
                    .map(|(a, _)| format!("http://{a}:{port}/"))
                    .collect::<Vec<_>>()
                    .join("、");
                if locations.is_empty() {
                    locations = format!("端口 {port}")
                }
                record("INFO", &format!("手机访问已打开：{locations}"))
            }
        })
        .map_err(|e| e.to_string())
}
