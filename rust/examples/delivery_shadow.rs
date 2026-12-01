//! File-backed integration replay of the normal delivery scheduler and state machine.
use answer_autopilot::cursor::delivery::{
    self, Composer, Error, Found, Result, Settings, WindowDelivery,
};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::collections::VecDeque;
use std::io::{self, BufRead, Write};

struct Replay {
    input: Value,
    trace: Vec<Value>,
    recovered: VecDeque<Value>,
    views: VecDeque<Value>,
    seconds: f64,
}
impl Replay {
    fn fail(&self, point: &str) -> Result<()> {
        if self.input["fail"] == point {
            Err(Error::Navigation("replay interrupted".into()))
        } else {
            Ok(())
        }
    }
}
impl WindowDelivery for Replay {
    fn now(&self) -> f64 {
        self.seconds
    }
    fn now_iso(&self) -> String {
        self.input["at"].as_str().unwrap_or_default().into()
    }
    fn paused(&self) -> bool {
        self.input["paused"] == true
    }
    fn read_boundary(&mut self, _: &str, _: &str, _: &Connection) -> Result<Value> {
        self.trace.push("boundary".into());
        Ok(self.input["before"].clone())
    }
    fn recover(&mut self, _: &str, _: &str, _: &Value) -> Result<Option<bool>> {
        self.trace.push("recover".into());
        Ok(self.recovered.pop_front().and_then(|v| v.as_bool()))
    }
    fn find_sent(&mut self, _: &str, _: &str, _: &Connection) -> Result<Found> {
        self.trace.push("find".into());
        Ok(Found {
            receipt: self.input["find"].as_bool(),
            after_anchor: self.input["after_anchor"] == true,
        })
    }
    fn inspect(&mut self, _: &str, open: bool) -> Result<Composer> {
        self.trace
            .push(if open { "open" } else { "capture" }.into());
        let view = self.views.pop_front().unwrap_or(Value::Null);
        if view == "wrong_group" {
            return Err(Error::Navigation(
                "GROUP_CHANGED_DURING_DELIVERY:切换".into(),
            ));
        }
        Ok(Composer {
            blank: view == "blank",
            enabled: view == "active",
        })
    }
    fn focus_editor(&mut self) -> Result<()> {
        self.trace.push("focus".into());
        self.fail("focus")
    }
    fn type_text(&mut self, body: &str) -> Result<()> {
        self.trace.push(json!(["type", body]));
        self.fail("type")
    }
    fn click_send(&mut self) -> Result<()> {
        self.trace.push("click_send".into());
        self.fail("click_send")
    }
    fn wait(&mut self, ms: u64) {
        self.seconds += ms as f64 / 1000.0;
    }
}
fn main() -> std::result::Result<(), Box<dyn std::error::Error>> {
    let path = std::env::args().nth(1).ok_or("disposable copy required")?;
    let mut db = Connection::open(path)?;
    let mut out = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let mut ui = Replay {
            input: v.clone(),
            trace: vec![],
            views: serde_json::from_value(v["views"].clone())?,
            recovered: serde_json::from_value(v["recovered"].clone())?,
            seconds: v["epoch"].as_f64().ok_or("epoch")?,
        };
        let config = Settings {
            limit: 1500,
            reply_prefix: "＠{name} ",
            ack_text: "收到",
            answer_delay: 0.0,
            segment_interval: 0.0,
        };
        let outcome = delivery::send_due(
            &mut db,
            &mut ui,
            v["group"].as_str().ok_or("group")?,
            &config,
            None,
        );
        let report = json!({"error":outcome.err().map(|e|e.to_string()),"trace":ui.trace});
        serde_json::to_writer(&mut out, &report)?;
        out.write_all(b"\n")?;
        out.flush()?;
    }
    Ok(())
}
