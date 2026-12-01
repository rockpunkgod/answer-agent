//! Deterministic offline performance benchmark harness for Answer Autopilot core paths.
//! Zero network calls, zero paid APIs, zero student PII.
use answer_autopilot::{
    answer_flow::{Models, Review, verdict},
    balance::HttpBalance,
    config::Settings,
    cursor::{
        controls::Rect,
        delivery::{self, Composer, Found, Settings as DeliverySettings, WindowDelivery},
        queue,
        receipts::{ChatPage, capture_boundary, same},
    },
    history_api::ApiError,
    intake::{StudentMessage, record_student},
    overview::Runtime,
    segments::{freeze_messages, humanize, split_summary, split_unclear, writing_blocks},
    service::question_review::check_summary,
    store::Store,
    usage::Usage,
    workbench_router::{
        Host, HostOperation, Workbench,
        http::{self, LocalRequest},
    },
};
use chrono::{DateTime, Utc};
use rusqlite::Connection;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::{collections::VecDeque, env, io, time::Instant};

fn hash_str(input: &str) -> String {
    format!("{:x}", Sha256::digest(input.as_bytes()))[..16].to_owned()
}

fn percentile(sorted: &[f64], p: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = ((p / 100.0) * (sorted.len() - 1) as f64).round() as usize;
    sorted[idx.min(sorted.len() - 1)]
}

fn measure_stateful<S, Setup, Run>(
    name: &str,
    iterations: usize,
    state: &mut S,
    mut setup: Setup,
    mut run: Run,
) -> Value
where
    Setup: FnMut(&mut S, usize),
    Run: FnMut(&mut S, usize) -> String,
{
    for i in 0..3.min(iterations) {
        setup(state, i);
        let _ = run(state, i);
    }
    let mut times_ms = Vec::with_capacity(iterations);
    let mut checksum = String::new();
    for i in 0..iterations {
        setup(state, i);
        let t0 = Instant::now();
        let digest = run(state, i);
        times_ms.push(t0.elapsed().as_secs_f64() * 1000.0);
        if i == 0 {
            checksum = digest;
        } else {
            assert_eq!(
                digest, checksum,
                "benchmark {name} produced non-deterministic output on iteration {i}"
            );
        }
    }
    let total_ms: f64 = times_ms.iter().sum();
    times_ms.sort_by(f64::total_cmp);
    let mean = total_ms / times_ms.len().max(1) as f64;
    let ops_per_sec = if total_ms > 0.0 {
        (iterations as f64) / (total_ms / 1000.0)
    } else {
        0.0
    };
    json!({
        "name": name,
        "iterations": iterations,
        "p50_ms": (percentile(&times_ms, 50.0) * 1000.0).round() / 1000.0,
        "p95_ms": (percentile(&times_ms, 95.0) * 1000.0).round() / 1000.0,
        "mean_ms": (mean * 1000.0).round() / 1000.0,
        "ops_per_sec": (ops_per_sec * 100.0).round() / 100.0,
        "output_checksum": checksum,
    })
}

fn measure<F>(name: &str, iterations: usize, mut f: F) -> Value
where
    F: FnMut(usize) -> String,
{
    let mut unit = ();
    measure_stateful(name, iterations, &mut unit, |_, _| {}, |_, i| f(i))
}

struct BenchModels;
impl Models for BenchModels {
    fn answer(&mut self, _: &Value, _: &mut Value, _: usize, _: usize) -> Result<String, String> {
        Ok("第21题结合原文细节应选 C。\n【汇总】21 C".into())
    }
    fn verdict(
        &mut self,
        _: &Value,
        _: &Value,
        _: &Value,
        _: &Value,
        _: &str,
        _: &str,
    ) -> Result<Value, String> {
        Ok(json!({"21": ["C", "原文对应选项C"]}))
    }
    fn classify(&mut self, _: &Value) -> Result<Value, String> {
        Ok(json!({}))
    }
    fn resend_request(&mut self, _: &str, _: &str, fixed: &str) -> Result<String, String> {
        Ok(fixed.to_owned())
    }
    fn human_sentence(&mut self, s: &str) -> Result<String, String> {
        Ok(s.to_owned())
    }
}

struct BenchWindow {
    now: f64,
    views: VecDeque<Composer>,
    recovered: VecDeque<Option<bool>>,
}
impl WindowDelivery for BenchWindow {
    fn now(&self) -> f64 {
        self.now
    }
    fn now_iso(&self) -> String {
        "2026-12-01T12:00:00+09:00".into()
    }
    fn paused(&self) -> bool {
        false
    }
    fn read_boundary(&mut self, _: &str, _: &str, _: &Connection) -> delivery::Result<Value> {
        Ok(json!({"version": 4, "tail": [], "observed_edge": {}, "confirmed_edge": ""}))
    }
    fn recover(&mut self, _: &str, _: &str, _: &Value) -> delivery::Result<Option<bool>> {
        Ok(self.recovered.pop_front().flatten())
    }
    fn find_sent(&mut self, _: &str, _: &str, _: &Connection) -> delivery::Result<Found> {
        Ok(Found {
            receipt: Some(true),
            after_anchor: false,
        })
    }
    fn inspect(&mut self, _: &str, _: bool) -> delivery::Result<Composer> {
        Ok(self.views.pop_front().unwrap_or(Composer {
            blank: true,
            enabled: true,
        }))
    }
    fn focus_editor(&mut self) -> delivery::Result<()> {
        Ok(())
    }
    fn type_text(&mut self, _: &str) -> delivery::Result<()> {
        Ok(())
    }
    fn click_send(&mut self) -> delivery::Result<()> {
        Ok(())
    }
    fn wait(&mut self, ms: u64) {
        self.now += ms as f64 / 1000.0;
    }
}

struct BenchHost;
impl Host for BenchHost {
    fn execute(
        &mut self,
        _: HostOperation,
        _: &Settings,
        _: &Connection,
        _: &Value,
    ) -> Result<Value, ApiError> {
        Ok(json!({"ok": true}))
    }
    fn frame(&mut self, _: &Settings, _: Option<&str>) -> Result<Vec<u8>, ApiError> {
        Ok(vec![])
    }
    fn fetch_balance(&mut self, _: &str) -> Result<HttpBalance, String> {
        Ok(HttpBalance {
            status: 200,
            data: br#"{"is_available":true}"#.to_vec(),
        })
    }
}

fn main() {
    let iters: usize = env::args()
        .nth(1)
        .and_then(|s| s.parse().ok())
        .unwrap_or(30)
        .max(5);

    let mut results = Vec::new();

    // 1. Segmentation, unclear extraction, summary checking & humanization
    results.push(measure("segments_freeze_and_humanize", iters * 5, |_| {
        let raw = "图片4里的第21题根据第一段选 B。\n\n第22题结合转折选 D。\n【看不清】第23空\n【范文开始】Dear Tom,\nThanks for writing.\nBest,\nLi Hua【范文结束】\n【汇总】21 B，22 D，23 待定";
        let (clean, unclear) = split_unclear(raw);
        let (body, summary) = split_summary(&clean);
        let check = check_summary(body, summary, false);
        let human = humanize(body, None);
        let blocks = writing_blocks(&human);
        let msgs = freeze_messages(&blocks, "＠学生甲 ", 1500).unwrap();
        hash_str(&format!("{unclear:?}|{check}|{msgs:?}"))
    }));

    // 2. Cursor boundary capture & bubble matching across 40 rows
    {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(&dir.path().join("cursor.db")).unwrap();
        let chat = Rect {
            left: 200,
            top: 60,
            right: 900,
            bottom: 700,
        };
        let rows: Vec<Value> = (0..40)
            .map(|i| {
                json!({
                    "side": if i % 2 == 0 { "left" } else { "right" },
                    "sender": format!("学生{}", i % 5),
                    "kind": "text",
                    "fingerprint": format!("第{}题请结合第二段细节分析选项B和选项C的区别", i + 1),
                    "text": format!("第{}题请结合第二段细节分析选项B和选项C的区别", i + 1),
                    "cut": false,
                    "box": [220, 80 + i * 12, 820, 90 + i * 12]
                })
            })
            .collect();
        let probe = rows[38].clone();
        let page = ChatPage { chat, rows };
        results.push(measure("cursor_boundary_and_matching", iters * 2, |_| {
            let b = capture_boundary(store.connection(), "测试", &page).unwrap();
            let hits = page.rows.iter().filter(|r| same(r, &probe)).count();
            hash_str(&format!("{}|{hits}", b["tail"]))
        }));
    }

    // 3. High-load ticket intake & multi-group queue scheduling throughput (20 tickets/iter)
    {
        let dir = tempfile::tempdir().unwrap();
        let mut store = Store::open(&dir.path().join("intake.db")).unwrap();
        let groups = ["群1".to_owned(), "群2".to_owned(), "群3".to_owned()];
        results.push(measure_stateful(
            "intake_and_queue_throughput",
            iters,
            &mut store,
            |store, _| {
                store
                    .connection()
                    .execute_batch(
                        "DELETE FROM messages; DELETE FROM questions; DELETE FROM kv; DELETE FROM events; DELETE FROM sqlite_sequence;",
                    )
                    .unwrap();
            },
            |store, _| {
                let mut ids = Vec::new();
                for idx in 0..20 {
                    let g = &groups[idx % groups.len()];
                    let student = format!("学生{idx}");
                    let text = format!("老师帮我看第{}题", idx + 1);
                    let m = StudentMessage {
                        group: g,
                        sender: &student,
                        kind: "text",
                        text: &text,
                        image_path: None,
                        fingerprint: &text,
                        quoted_json: None,
                    };
                    let (qid, _) = record_student(
                        store.connection_mut(),
                        &m,
                        false,
                        1000.0 + idx as f64,
                        "2026-12-01T10:00:00+09:00",
                    )
                    .unwrap();
                    store
                        .connection()
                        .execute(
                            "UPDATE questions SET status='ANSWERED', ack_state='SENT', ack_at=1000.0, answer='解析。' WHERE id=?",
                            [qid],
                        )
                        .unwrap();
                    ids.push(qid);
                }
                let mut served = Vec::new();
                for step in 0..6 {
                    if let Some(job) = queue::next_job(
                        store.connection_mut(),
                        &groups,
                        2000.0 + step as f64 * 15.0,
                        300.0,
                    )
                    .unwrap()
                    {
                        let g = job["group"].as_str().unwrap().to_owned();
                        queue::yielded(
                            store.connection_mut(),
                            &g,
                            10.0,
                            2000.0 + step as f64 * 15.0,
                        )
                        .unwrap();
                        served.push(g);
                    }
                }
                hash_str(&format!("{ids:?}|{served:?}"))
            },
        ));
    }

    // 4. Objective verdict voting & rewrite verification (offline mock model)
    {
        let dir = tempfile::tempdir().unwrap();
        let mut store = Store::open(&dir.path().join("verdict.db")).unwrap();
        let cfg = Settings::load(dir.path());
        let row = json!({"id": 1, "group_name": "测试"});
        let q = json!({
            "image_catalog": [{"id": 10, "image_number": 1}],
            "grading": {"images": [{"message_id": 10, "materials": [{"type": "阅读理解", "items": [{"number": 21, "mark": "错", "correction": "C"}]}]}]},
            "answer_keys": []
        });
        results.push(measure_stateful(
            "verdict_voting_and_rewrite",
            iters * 2,
            &mut store,
            |store, _| {
                store
                    .connection()
                    .execute_batch("DELETE FROM events; DELETE FROM kv;")
                    .unwrap();
            },
            |store, _| {
                let ctx = Review {
                    cfg: &cfg,
                    db: store.connection(),
                    row: &row,
                    index: 1,
                    total: 1,
                };
                let mut task = json!({"type": "阅读理解", "targets": "21", "images": [1]});
                let mut models = BenchModels;
                let revised = verdict::check(
                    &ctx,
                    &mut models,
                    &q,
                    &mut task,
                    "第21题选 A。",
                    "21 A",
                    &json!({}),
                )
                .unwrap();
                hash_str(revised.as_deref().unwrap_or(""))
            },
        ));
    }

    // 5. Delivery crash-recovery & ledger commit latency
    {
        let dir = tempfile::tempdir().unwrap();
        let mut store = Store::open(&dir.path().join("delivery.db")).unwrap();
        let dcfg = DeliverySettings {
            limit: 1500,
            reply_prefix: "＠{name} ",
            ack_text: "收到",
            answer_delay: 300.0,
            segment_interval: 10.0,
        };
        results.push(measure_stateful(
            "delivery_crash_recovery",
            iters,
            &mut store,
            |store, _| {
                store
                    .connection()
                    .execute_batch("DELETE FROM questions; DELETE FROM kv; DELETE FROM events;")
                    .unwrap();
                store
                    .connection()
                    .execute(
                        "INSERT INTO questions(id,group_name,student,status,created_at,updated_at,answer,ack_state,ack_at,sent_segments) VALUES(1,'测试','学生甲','ANSWERED','2026-12-01T10:00:00+09:00',1000.0,'第一段。\n\n第二段。','SENT',1000.0,0)",
                        [],
                    )
                    .unwrap();
                store
                    .put(
                        "delivery_pending:1",
                        &json!({
                            "kind": "answer", "index": 0, "text": "＠学生甲 第一段。", "phase": "submitting", "at": 2000.0,
                            "before": {"version": 4, "tail": [], "observed_edge": {}, "confirmed_edge": ""}
                        }),
                    )
                    .unwrap();
            },
            |store, _| {
                let mut ui = BenchWindow {
                    now: 2020.0,
                    views: VecDeque::new(),
                    recovered: VecDeque::from([Some(true)]),
                };
                delivery::send_due(store.connection_mut(), &mut ui, "测试", &dcfg, None).unwrap();
                let sent: i64 = store
                    .connection()
                    .query_row("SELECT sent_segments FROM questions WHERE id=1", [], |r| {
                        r.get(0)
                    })
                    .unwrap();
                hash_str(&format!("sent={sent}"))
            },
        ));
    }

    // 6. Workbench HTTP /api/overview dispatch latency
    {
        let dir = tempfile::tempdir().unwrap();
        let bundle = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../helpdesk/autopilot");
        let mut app = Workbench::open(dir.path(), &bundle).unwrap();
        let health = json!({});
        let rt = Runtime {
            moment: DateTime::parse_from_rfc3339("2026-12-01T12:00:00+09:00")
                .unwrap()
                .with_timezone(&Utc),
            pid: 1,
            started_at: "2026-12-01T11:00:00+09:00",
            worker_alive: true,
            worker_restarts: 0,
            health: &health,
        };
        let mut host = BenchHost;
        let req = LocalRequest {
            method: "GET",
            target: "/api/overview",
            port: 8770,
            headers: vec![("Host", "127.0.0.1:8770")],
        };
        results.push(measure("workbench_overview_dispatch", iters * 2, |_| {
            let reply = http::dispatch(&mut app, &req, &mut io::empty(), &rt, &mut host).unwrap();
            let v: Value = serde_json::from_slice(&reply.bytes).unwrap();
            hash_str(&format!(
                "{}|{}",
                reply.status, v["service"]["worker_alive"]
            ))
        }));
    }

    // 7. Monthly usage JSONL write & 24h summary aggregation
    {
        let at = 1_796_000_000.0;
        let mut nums = Map::new();
        nums.insert("prompt".into(), json!(4000));
        nums.insert("hit".into(), json!(3200));
        nums.insert("miss".into(), json!(800));
        nums.insert("output".into(), json!(600));
        let dir = tempfile::tempdir().unwrap();
        let mut holder = dir;
        results.push(measure_stateful(
            "usage_ledger_aggregation",
            iters,
            &mut holder,
            |dir, _| {
                for entry in std::fs::read_dir(dir.path()).unwrap().flatten() {
                    let _ = std::fs::remove_file(entry.path());
                }
            },
            |dir, _| {
                let u = Usage::new(dir.path());
                for i in 0..50 {
                    u.for_question(i).record_at(
                        at + i as f64,
                        "deepseek",
                        "answer",
                        "deepseek-reasoner",
                        &nums,
                        None,
                    );
                }
                let summary = u.summary_at(24.0, at + 100.0);
                hash_str(&summary.to_string())
            },
        ));
    }

    // 8. Optional native-ocr FTS5 paper bank search benchmark
    #[cfg(all(windows, feature = "native-ocr"))]
    {
        use answer_autopilot::worker::search_native::bank;
        let dir = tempfile::tempdir().unwrap();
        let verified = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../helpdesk/autopilot/verified_papers.json");
        let db = bank::open(dir.path(), &verified).unwrap();
        results.push(measure("paper_bank_fts_lookup", iters * 2, |_| {
            let found = bank::find(
                &db,
                "coastal wetland birds migrating volunteers paragraph question",
                "",
                None,
                false,
            )
            .unwrap();
            hash_str(&format!(
                "{}|{}",
                found["candidates"].as_array().map(|a| a.len()).unwrap_or(0),
                found["longest"]
            ))
        }));
    }

    let report = json!({
        "schema_version": 1,
        "version": env!("AA_RELEASE_VERSION"),
        "display_version": env!("AA_DISPLAY_VERSION"),
        "git_sha": env!("AA_GIT_SHA"),
        "git_dirty": env!("AA_GIT_DIRTY") == "true",
        "native_ocr": cfg!(feature = "native-ocr"),
        "benchmarks": results,
    });
    println!("{}", serde_json::to_string_pretty(&report).unwrap());
}
