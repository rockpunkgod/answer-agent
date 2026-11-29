use chrono::Local;
use std::{
    fs::{self, OpenOptions},
    io::{self, Write},
    path::{Path, PathBuf},
    sync::Mutex,
};

/// Same on-disk format as the worker's rotating Python log, including backup names.
pub struct Log {
    path: PathBuf,
    guard: Mutex<()>,
}
impl Log {
    pub fn new(home: &Path) -> Self {
        Self {
            path: home.join("autopilot.log"),
            guard: Mutex::new(()),
        }
    }
    pub fn write(&self, level: &str, topic: &str, text: &str) {
        if let Err(e) = self.append(level, topic, text) {
            eprintln!("cannot update {}: {e}", self.path.display());
        }
    }
    fn append(&self, level: &str, topic: &str, text: &str) -> io::Result<()> {
        let _guard = self.guard.lock().unwrap();
        let line = format!(
            "{} {level} {} {topic} {text}\r\n",
            Local::now().format("%Y-%m-%d %H:%M:%S,%3f"),
            std::process::id()
        );
        if fs::metadata(&self.path).is_ok_and(|m| m.len() + line.len() as u64 >= 5_000_000) {
            let bak = |i| self.path.with_file_name(format!("autopilot.log.{i}"));
            for index in (1..=5).rev() {
                let from = if index == 1 {
                    self.path.clone()
                } else {
                    bak(index - 1)
                };
                if from.is_file() {
                    let target = bak(index);
                    if target.is_file() {
                        fs::remove_file(&target)?;
                    }
                    fs::rename(&from, &target)?;
                }
            }
        }
        OpenOptions::new()
            .append(true)
            .create(true)
            .open(&self.path)?
            .write_all(line.as_bytes())
    }
}
