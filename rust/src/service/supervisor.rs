use chrono::{Local, SecondsFormat};
use rusqlite::{Connection, params};
use std::{
    path::Path,
    process::{Child, Command, Stdio},
    sync::{Arc, Condvar, Mutex},
    thread::{self, JoinHandle},
    time::{Duration, Instant, SystemTime},
};

#[derive(Default)]
struct State {
    stop: bool,
    restart: bool,
    child_alive: bool,
    restarts: u32,
}

#[derive(Default)]
pub struct Control {
    inner: Mutex<State>,
    wake: Condvar,
}
impl Control {
    pub fn stopping(&self) -> bool {
        self.inner.lock().unwrap().stop
    }
    pub fn stop(&self) {
        self.inner.lock().unwrap().stop = true;
        self.wake.notify_all();
    }
    pub fn request_restart(&self) {
        self.inner.lock().unwrap().restart = true;
        self.wake.notify_all();
    }
    pub fn wait_for_stop(&self, duration: Duration) -> bool {
        let state = self.inner.lock().unwrap();
        self.wake
            .wait_timeout_while(state, duration, |s| !s.stop)
            .unwrap()
            .0
            .stop
    }
    pub(crate) fn worker(&self) -> (bool, u32) {
        let s = self.inner.lock().unwrap();
        (s.child_alive, s.restarts)
    }
    fn wait_for_restart(&self, duration: Duration) -> bool {
        let s = self.inner.lock().unwrap();
        let (mut s, _) = self
            .wake
            .wait_timeout_while(s, duration, |s| !s.stop && !s.restart)
            .unwrap();
        std::mem::take(&mut s.restart)
    }
}

pub(crate) fn command(executable: &Path, home: &Path, verb: &str, own_group: bool) -> Command {
    let mut cmd = Command::new(executable);
    cmd.arg(verb)
        .env("ANSWER_AUTOPILOT_HOME", home)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        use windows_sys::Win32::System::Threading::{CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW};
        cmd.creation_flags(
            CREATE_NO_WINDOW
                | if own_group {
                    CREATE_NEW_PROCESS_GROUP
                } else {
                    0
                },
        );
    }
    cmd
}
pub(crate) fn event(db: &Connection, level: &str, text: &str) -> rusqlite::Result<()> {
    db.execute(
        "INSERT INTO events(at,level,text) VALUES(?,?,?)",
        params![
            Local::now().to_rfc3339_opts(SecondsFormat::Secs, false),
            level,
            text.chars().take(2000).collect::<String>()
        ],
    )?;
    db.execute(
        "DELETE FROM events WHERE id<(SELECT MAX(id)-5000 FROM events)",
        [],
    )?;
    Ok(())
}
fn kill_owned(child: &mut Child) {
    if let Ok(None) = child.try_wait() {
        let _ = child.kill();
        let _ = child.wait();
    }
}
pub(crate) fn start(
    executable: &Path,
    home: &Path,
    control: &Arc<Control>,
    log: Arc<super::log::Log>,
) -> Result<JoinHandle<()>, String> {
    let executable = executable.to_owned();
    let home = home.to_owned();
    let control = Arc::clone(control);
    let db = Connection::open(home.join("autopilot.db")).map_err(|e| e.to_string())?;
    db.busy_timeout(Duration::from_secs(30))
        .map_err(|e| e.to_string())?;
    thread::Builder::new()
        .name("supervisor".into())
        .spawn(move || {
            let report = |text: &str| {
                if let Err(e) = event(&db, "ERROR", text) {
                    eprintln!("supervisor could not record worker exit: {e}");
                }
            };
            let mut backoff: u64 = 5;
            while !control.stopping() {
                let since = Instant::now();
                log.write("INFO", "supervisor", "service: starting worker");
                let mut child = match command(&executable, &home, "run", false).spawn() {
                    Ok(c) => c,
                    Err(e) => {
                        log.write(
                            "ERROR",
                            "supervisor",
                            &format!("service: cannot start worker: {e}"),
                        );
                        report(&format!("工作进程启动失败，30 秒后再试：{e}"));
                        control.wait_for_stop(Duration::from_secs(30));
                        continue;
                    }
                };
                control.inner.lock().unwrap().child_alive = true;
                let trouble = loop {
                    match child.try_wait() {
                        Ok(Some(status)) => {
                            break Some(format!(
                                "工作进程意外退出（退出码 {}），已自动重启",
                                status
                                    .code()
                                    .map(|v| v.to_string())
                                    .unwrap_or_else(|| "None".into())
                            ));
                        }
                        Ok(None) => {}
                        Err(e) => {
                            kill_owned(&mut child);
                            break Some(format!("工作进程状态读取失败，已自动重启：{e}"));
                        }
                    }
                    let requested = control.wait_for_restart(Duration::from_secs(5));
                    if control.stopping() {
                        kill_owned(&mut child);
                        control.inner.lock().unwrap().child_alive = false;
                        return;
                    }
                    if requested {
                        log.write("INFO", "supervisor", "service: worker restart requested");
                        kill_owned(&mut child);
                        backoff = 0;
                        break None;
                    }
                    let age = std::fs::metadata(home.join("heartbeat"))
                        .and_then(|m| m.modified())
                        .map(|t| SystemTime::now().duration_since(t).unwrap_or_default())
                        .unwrap_or_else(|_| since.elapsed());
                    if since.elapsed().as_secs_f64() > 120. && age.as_secs_f64() > 600. {
                        log.write(
                            "ERROR",
                            "supervisor",
                            &format!(
                                "service: worker heartbeat stale ({}s), restarting",
                                age.as_secs()
                            ),
                        );
                        kill_owned(&mut child);
                        break Some(format!(
                            "工作进程 {} 分钟没有心跳（卡住了），已强制重启",
                            (age.as_secs_f64() / 60.).round_ties_even() as u64
                        ));
                    }
                };
                {
                    let mut s = control.inner.lock().unwrap();
                    s.child_alive = false;
                    if s.stop {
                        return;
                    }
                    s.restarts = s.restarts.saturating_add(1);
                }
                if let Some(text) = trouble {
                    report(&text)
                }
                log.write(
                    "WARNING",
                    "supervisor",
                    &format!(
                        "service: worker exited with {}",
                        child
                            .try_wait()
                            .ok()
                            .flatten()
                            .and_then(|s| s.code())
                            .map(|n| n.to_string())
                            .unwrap_or_else(|| "None".into())
                    ),
                );
                if backoff != 0 {
                    backoff = if since.elapsed().as_secs() > 600 {
                        5
                    } else {
                        (backoff * 2).min(300)
                    };
                }
                control.wait_for_stop(Duration::from_secs(backoff));
                if backoff == 0 {
                    backoff = 5
                }
            }
        })
        .map_err(|e| e.to_string())
}
