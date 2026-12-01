use super::{Control, Integrations};
use crate::{
    balance::{self, HttpBalance},
    config::Settings,
    history_api::ApiError,
    workbench_router::{Host, HostOperation},
};
use rusqlite::Connection;
use serde_json::Value;
use std::{
    path::{Path, PathBuf},
    sync::Arc,
    thread::JoinHandle,
};
pub struct Production;
pub fn bundle_dir(exe: &Path) -> PathBuf {
    let root = super::resource_root(exe.parent().unwrap_or_else(|| Path::new(".")));
    [
        root.join("_internal/helpdesk/autopilot"),
        root.join("helpdesk/autopilot"),
    ]
    .into_iter()
    .find(|p| p.join("ui/index.html").is_file())
    .unwrap_or_else(|| root.join("helpdesk/autopilot"))
}
impl Integrations for Production {
    fn host(&self) -> Box<dyn Host + Send> {
        Box::new(Production)
    }
    fn start(
        &self,
        settings: &Settings,
        control: Arc<Control>,
    ) -> Result<Vec<JoinHandle<()>>, String> {
        Ok(vec![
            super::mail::start(settings, Arc::clone(&control))?,
            super::keeper::start(settings, control)?,
        ])
    }
}
fn pending(op: HostOperation) -> ApiError {
    ApiError {
        status: 503,
        message: format!("Rust 版暂未接入此操作（{op:?}）"),
    }
}
impl Host for Production {
    fn execute(
        &mut self,
        op: HostOperation,
        s: &Settings,
        db: &Connection,
        _body: &Value,
    ) -> Result<Value, ApiError> {
        match op {
            HostOperation::RunArchive => super::archive::start_manual(s),
            #[cfg(windows)]
            HostOperation::TestWecom | HostOperation::TestLayout => {
                Ok(super::screen::test(matches!(op, HostOperation::TestLayout)))
            }
            #[cfg(windows)]
            HostOperation::RemoteInput => super::screen::input(_body),
            HostOperation::TestDeepseek => super::probes::test_deepseek(s, db),
            HostOperation::TestU2 => Ok(super::probes::test_u2(s)),
            HostOperation::TestMail => super::mail::test(s),
            HostOperation::MailPreview => super::mail::preview(s, db),
            _ => Err(pending(op)),
        }
    }
    fn frame(&mut self, _: &Settings, width: Option<&str>) -> Result<Vec<u8>, ApiError> {
        #[cfg(windows)]
        {
            super::screen::capture(width)
        }
        #[cfg(not(windows))]
        {
            let _ = width;
            Err(pending(HostOperation::RemoteFrame))
        }
    }
    fn fetch_balance(&mut self, key: &str) -> Result<HttpBalance, String> {
        balance::fetch_deepseek(key)
    }
}
