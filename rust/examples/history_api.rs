//! Isolated HTTP adapter for the native workbench. External operations use existing local receipts.
use answer_autopilot::{
    balance::HttpBalance,
    config::Settings,
    history_api::ApiError,
    overview::Runtime,
    workbench_router::{
        Host, HostOperation, Reply, Workbench,
        http::{LocalRequest, dispatch},
    },
};
use chrono::{DateTime, Utc};
use rusqlite::Connection;
use serde_json::Value;
use std::{env, error::Error, fs, path::PathBuf};
use tiny_http::{Header, Response, Server, StatusCode};

struct RecordedHost(Value);
impl Host for RecordedHost {
    fn execute(
        &mut self,
        op: HostOperation,
        _settings: &Settings,
        _db: &Connection,
        _body: &Value,
    ) -> Result<Value, ApiError> {
        self.0
            .get(format!("{op:?}"))
            .cloned()
            .ok_or_else(|| ApiError {
                status: 503,
                message: format!("shadow has no recorded result for {op:?}"),
            })
    }
    fn frame(&mut self, _settings: &Settings, _width: Option<&str>) -> Result<Vec<u8>, ApiError> {
        Err(ApiError {
            status: 503,
            message: "shadow has no desktop frame".into(),
        })
    }
    fn fetch_balance(&mut self, _key: &str) -> Result<HttpBalance, String> {
        let receipt = &self.0["DeepSeekBalance"];
        let status = receipt["status"]
            .as_u64()
            .ok_or("no recorded DeepSeek balance")? as u16;
        Ok(HttpBalance {
            status,
            data: receipt["body"].to_string().into_bytes(),
        })
    }
}
fn main() -> Result<(), Box<dyn Error + Send + Sync>> {
    let home = PathBuf::from(
        env::args_os()
            .nth(1)
            .ok_or("expected frozen data directory")?,
    );
    let bundle = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../helpdesk/autopilot");
    let mut api = Workbench::open(&home, &bundle).map_err(|err| err.message)?;
    let frozen: Value = fs::read(home.join("shadow-runtime.json"))
        .ok()
        .and_then(|b| serde_json::from_slice(&b).ok())
        .unwrap_or(Value::Null);
    let moment = frozen["millis"]
        .as_i64()
        .and_then(DateTime::<Utc>::from_timestamp_millis)
        .unwrap_or_else(Utc::now);
    let started = moment.to_rfc3339();
    let runtime = Runtime {
        moment,
        pid: std::process::id(),
        started_at: frozen["started_at"].as_str().unwrap_or(&started),
        worker_alive: false,
        worker_restarts: 0,
        health: &frozen["health"],
    };
    let mut host = RecordedHost(frozen["host_receipts"].clone());
    let server = Server::http(("127.0.0.1", 0))?;
    let address = server
        .server_addr()
        .to_ip()
        .ok_or("expected TCP listener")?;
    println!("{address}");
    for mut request in server.incoming_requests() {
        let target = request.url().to_owned();
        let method = request.method().as_str().to_owned();
        let headers: Vec<_> = request
            .headers()
            .iter()
            .map(|h| (h.field.as_str().to_string(), h.value.to_string()))
            .collect();
        let head = LocalRequest {
            port: address.port(),
            method: &method,
            target: &target,
            headers: headers
                .iter()
                .map(|(k, v)| (k.as_str(), v.as_str()))
                .collect(),
        };
        let reply = dispatch(&mut api, &head, request.as_reader(), &runtime, &mut host)
            .unwrap_or_else(Reply::error);
        let mut response = Response::from_data(reply.bytes)
            .with_status_code(StatusCode(reply.status))
            .with_chunked_threshold(usize::MAX);
        for (k, v) in head.response_headers(reply.mime) {
            response.add_header(Header::from_bytes(k, v).expect("static response header"));
        }
        if let Err(e) = request.respond(response) {
            eprintln!("loopback response failed: {e}");
        }
    }
    Ok(())
}
