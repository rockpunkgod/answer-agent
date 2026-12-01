use answer_autopilot::{
    cursor::{
        delivery::{self, Composer, Error, Found, Settings as DeliverySettings, WindowDelivery},
        ledger::{self, Receipt},
        queue,
    },
    store::Store,
};
use rusqlite::params;
use serde_json::{Value, json};
use std::collections::VecDeque;

struct MockWindow {
    now: f64,
    iso: String,
    paused: bool,
    views: VecDeque<Result<Composer, Error>>,
    recovered: VecDeque<Option<bool>>,
    find: Found,
    fail_on: Option<&'static str>,
    withdraw_on_type: Option<(std::path::PathBuf, i64)>,
    typed: Vec<String>,
    sent_clicks: usize,
}

impl MockWindow {
    fn new(now: f64) -> Self {
        Self {
            now,
            iso: "2026-12-01T10:10:00+09:00".into(),
            paused: false,
            views: VecDeque::new(),
            recovered: VecDeque::new(),
            find: Found {
                receipt: None,
                after_anchor: false,
            },
            fail_on: None,
            withdraw_on_type: None,
            typed: vec![],
            sent_clicks: 0,
        }
    }
}

impl WindowDelivery for MockWindow {
    fn now(&self) -> f64 {
        self.now
    }
    fn now_iso(&self) -> String {
        self.iso.clone()
    }
    fn paused(&self) -> bool {
        self.paused
    }
    fn read_boundary(
        &mut self,
        _: &str,
        _: &str,
        _: &rusqlite::Connection,
    ) -> delivery::Result<Value> {
        Ok(json!({"version": 4, "tail": [], "observed_edge": {}, "confirmed_edge": ""}))
    }
    fn recover(&mut self, _: &str, _: &str, _: &Value) -> delivery::Result<Option<bool>> {
        Ok(self.recovered.pop_front().flatten())
    }
    fn find_sent(&mut self, _: &str, _: &str, _: &rusqlite::Connection) -> delivery::Result<Found> {
        Ok(Found {
            receipt: self.find.receipt,
            after_anchor: self.find.after_anchor,
        })
    }
    fn inspect(&mut self, _: &str, _: bool) -> delivery::Result<Composer> {
        self.views.pop_front().unwrap_or(Ok(Composer {
            blank: true,
            enabled: false,
        }))
    }
    fn focus_editor(&mut self) -> delivery::Result<()> {
        if self.fail_on == Some("focus") {
            return Err(Error::Navigation("focus failed".into()));
        }
        Ok(())
    }
    fn type_text(&mut self, body: &str) -> delivery::Result<()> {
        self.typed.push(body.to_owned());
        if let Some((db_path, qid)) = self.withdraw_on_type.take() {
            let other = Store::open(&db_path).unwrap();
            other
                .connection()
                .execute("UPDATE questions SET status='SKIPPED' WHERE id=?", [qid])
                .unwrap();
        }
        if self.fail_on == Some("type") {
            return Err(Error::Navigation("type interrupted".into()));
        }
        Ok(())
    }
    fn click_send(&mut self) -> delivery::Result<()> {
        self.sent_clicks += 1;
        if self.fail_on == Some("click_send") {
            return Err(Error::Navigation("crash right after click_send".into()));
        }
        Ok(())
    }
    fn wait(&mut self, ms: u64) {
        self.now += ms as f64 / 1000.0;
    }
}

fn cfg() -> DeliverySettings<'static> {
    DeliverySettings {
        limit: 1500,
        reply_prefix: "＠{name} ",
        ack_text: "收到，老师马上看～",
        answer_delay: 300.0,
        segment_interval: 10.0,
    }
}

fn seed_answered(
    store: &Store,
    group: &str,
    student: &str,
    status: &str,
    ack_state: &str,
    answer: &str,
) -> i64 {
    store
        .connection()
        .execute(
            "INSERT INTO questions(group_name,student,status,created_at,updated_at,answer,ack_state,ack_at,sent_segments) VALUES(?,?,?,'2026-12-01T10:00:00+09:00',1000.0,?,?,1000.0,0)",
            params![group, student, status, answer, ack_state],
        )
        .unwrap();
    store.connection().last_insert_rowid()
}

#[test]
fn fs_delivery_001_wrong_group_title_aborts_before_typing_or_sending() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();
    let qid = seed_answered(&store, "测试", "学生甲", "ANSWERED", "SENT", "第一段解析。");

    let mut ui = MockWindow::new(2000.0);
    ui.views.push_back(Err(Error::Navigation(
        "GROUP_CHANGED_DURING_DELIVERY:别的群".into(),
    )));
    let err =
        delivery::send_due(store.connection_mut(), &mut ui, "测试", &cfg(), None).unwrap_err();
    assert!(err.to_string().contains("GROUP_CHANGED_DURING_DELIVERY"));
    assert!(ui.typed.is_empty());
    assert_eq!(ui.sent_clicks, 0);

    let sent: i64 = store
        .connection()
        .query_row(
            "SELECT sent_segments FROM questions WHERE id=?",
            [qid],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(sent, 0);
}

#[test]
fn fs_delivery_002_existing_unrelated_draft_is_preserved_without_overwrite() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();
    seed_answered(&store, "测试", "学生甲", "ANSWERED", "SENT", "第一段解析。");

    let mut ui = MockWindow::new(2000.0);
    // Composer is NOT blank -> human draft exists.
    ui.views.push_back(Ok(Composer {
        blank: false,
        enabled: true,
    }));
    let err =
        delivery::send_due(store.connection_mut(), &mut ui, "测试", &cfg(), None).unwrap_err();
    assert!(err.to_string().contains("COMPOSER_DRAFT_PRESERVED"));
    assert!(ui.typed.is_empty());
    assert_eq!(ui.sent_clicks, 0);
}

#[test]
fn fs_delivery_003_crash_after_submit_recovers_without_duplicate_when_found_in_chat() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();
    let qid = seed_answered(
        &store,
        "测试",
        "学生甲",
        "ANSWERED",
        "SENT",
        "第一段解析。\n\n第二段解析。",
    );

    // Step 1: Process crashes right after clicking send on segment 1.
    let mut crash_ui = MockWindow::new(2000.0);
    crash_ui.views.push_back(Ok(Composer {
        blank: true,
        enabled: false,
    }));
    crash_ui.views.push_back(Ok(Composer {
        blank: true,
        enabled: false,
    }));
    crash_ui.views.push_back(Ok(Composer {
        blank: false,
        enabled: true,
    }));
    crash_ui.fail_on = Some("click_send");
    let err = delivery::send_due(store.connection_mut(), &mut crash_ui, "测试", &cfg(), None)
        .unwrap_err();
    assert!(
        err.to_string().contains("crash right after click_send"),
        "unexpected err: {err}"
    );
    assert!(
        store
            .get(&format!("delivery_pending:{qid}"))
            .unwrap()
            .is_some(),
        "submitting checkpoint must persist across crash"
    );

    // Step 2: Restarted process sees pending receipt and readback confirms segment 1 already landed.
    let mut recover_ui = MockWindow::new(2030.0);
    recover_ui.recovered.push_back(Some(true));
    delivery::send_due(
        store.connection_mut(),
        &mut recover_ui,
        "测试",
        &cfg(),
        None,
    )
    .unwrap();
    assert!(
        recover_ui.typed.is_empty(),
        "must NOT re-type already delivered segment"
    );
    assert_eq!(recover_ui.sent_clicks, 0);

    let (status, sent): (String, i64) = store
        .connection()
        .query_row(
            "SELECT status, sent_segments FROM questions WHERE id=?",
            [qid],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(status, "SENDING");
    assert_eq!(sent, 1);
    assert!(
        store
            .get(&format!("delivery_pending:{qid}"))
            .unwrap()
            .is_none()
    );

    // Step 3: Next turn sends segment 2 cleanly and marks SENT.
    let mut seg2_ui = MockWindow::new(2060.0);
    seg2_ui.views.push_back(Ok(Composer {
        blank: true,
        enabled: false,
    }));
    seg2_ui.views.push_back(Ok(Composer {
        blank: true,
        enabled: false,
    }));
    seg2_ui.views.push_back(Ok(Composer {
        blank: false,
        enabled: true,
    }));
    seg2_ui.recovered.push_back(Some(true));
    delivery::send_due(store.connection_mut(), &mut seg2_ui, "测试", &cfg(), None).unwrap();
    assert_eq!(seg2_ui.typed, vec!["第二段解析。"]);
    assert_eq!(seg2_ui.sent_clicks, 1);

    let (final_status, final_sent): (String, i64) = store
        .connection()
        .query_row(
            "SELECT status, sent_segments FROM questions WHERE id=?",
            [qid],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(final_status, "SENT");
    assert_eq!(final_sent, 2);
}

#[test]
fn fs_delivery_004_multi_group_round_robin_and_ledger_idempotency() {
    let dir = tempfile::tempdir().unwrap();
    let mut store = Store::open(&dir.path().join("autopilot.db")).unwrap();
    seed_answered(&store, "群A", "学生1", "ANSWERED", "SENT", "群A答案");
    seed_answered(&store, "群B", "学生2", "ANSWERED", "SENT", "群B答案");

    let groups = vec!["群A".to_owned(), "群B".to_owned()];
    let first = queue::next_job(store.connection_mut(), &groups, 2000.0, 300.0)
        .unwrap()
        .unwrap();
    let first_group = first["group"].as_str().unwrap().to_owned();
    // Yielding first_group moves it to the tail and applies segment_interval cooldown.
    queue::yielded(store.connection_mut(), &first_group, 10.0, 2000.0).unwrap();

    let second = queue::next_job(store.connection_mut(), &groups, 2001.0, 300.0)
        .unwrap()
        .unwrap();
    assert_ne!(
        second["group"].as_str().unwrap(),
        first_group,
        "second turn must serve the other group fairly"
    );

    // Send ledger append is idempotent for identical (question_id, kind, index, text).
    let tx = store.connection_mut().transaction().unwrap();
    let receipt = Receipt {
        group: "测试",
        text: "＠学生1 群A答案",
        question_id: Some(1),
        index: Some(0),
        kind: "answer",
    };
    let id1 = ledger::append_at(&tx, &receipt, "2026-12-01T10:10:00+09:00").unwrap();
    let id2 = ledger::append_at(&tx, &receipt, "2026-12-01T10:10:05+09:00").unwrap();
    tx.commit().unwrap();
    assert_eq!(id1, id2, "duplicate receipt append must return existing id");
}

#[test]
fn fs_delivery_006_two_strike_absent_resends_and_mid_typing_withdrawal_aborts() {
    let dir = tempfile::tempdir().unwrap();
    let db_path = dir.path().join("autopilot.db");
    let mut store = Store::open(&db_path).unwrap();

    // Part A: 2-strike absent readback (>= 20s apart) clears stale pending and resends safely.
    let q1 = seed_answered(&store, "测试", "学生甲", "ANSWERED", "SENT", "重发段落。");
    store
        .put(
            &format!("delivery_pending:{q1}"),
            &json!({
                "kind": "answer", "index": 0, "text": "＠学生甲 重发段落。", "phase": "submitting", "at": 2000.0,
                "before": {"version": 4, "tail": [], "observed_edge": {}, "confirmed_edge": ""}
            }),
        )
        .unwrap();

    // 1st absent check -> waits without resending yet.
    let mut ui1 = MockWindow::new(2005.0);
    ui1.recovered.push_back(Some(false));
    let err1 =
        delivery::send_due(store.connection_mut(), &mut ui1, "测试", &cfg(), None).unwrap_err();
    assert!(
        err1.to_string().contains("稍后再核对一次"),
        "expected first absent check to wait, got: {err1}"
    );
    assert_eq!(ui1.sent_clicks, 0);

    // 2nd absent check >= 20s later -> confirms absent, clears pending, and resends once.
    let mut ui2 = MockWindow::new(2030.0);
    ui2.recovered.push_back(Some(false));
    ui2.views.push_back(Ok(Composer {
        blank: true,
        enabled: false,
    }));
    ui2.views.push_back(Ok(Composer {
        blank: true,
        enabled: false,
    }));
    ui2.views.push_back(Ok(Composer {
        blank: false,
        enabled: true,
    }));
    ui2.recovered.push_back(Some(true));
    delivery::send_due(store.connection_mut(), &mut ui2, "测试", &cfg(), None).unwrap();
    assert_eq!(ui2.sent_clicks, 1);
    let st1: String = store
        .connection()
        .query_row("SELECT status FROM questions WHERE id=?", [q1], |r| {
            r.get(0)
        })
        .unwrap();
    assert_eq!(st1, "SENT");

    // Part B: Ticket marked SKIPPED in workbench mid-typing MUST abort before click_send.
    let q2 = seed_answered(&store, "测试", "学生乙", "ANSWERED", "SENT", "待撤回段落。");
    let mut ui3 = MockWindow::new(2100.0);
    ui3.views.push_back(Ok(Composer {
        blank: true,
        enabled: false,
    }));
    ui3.views.push_back(Ok(Composer {
        blank: true,
        enabled: false,
    }));
    ui3.withdraw_on_type = Some((db_path.clone(), q2));
    delivery::send_due(store.connection_mut(), &mut ui3, "测试", &cfg(), None).unwrap();
    assert_eq!(
        ui3.sent_clicks, 0,
        "must NEVER click send after mid-typing withdrawal"
    );
    assert!(
        store
            .get(&format!("delivery_pending:{q2}"))
            .unwrap()
            .is_none(),
        "withdrawn pending checkpoint must be cleared"
    );
    let withdraw_note: String = store
        .connection()
        .query_row(
            "SELECT text FROM events WHERE question_id=? ORDER BY id DESC LIMIT 1",
            [q2],
            |r| r.get(0),
        )
        .unwrap();
    assert!(
        withdraw_note.contains("已跳过") && withdraw_note.contains("已停止提交"),
        "expected withdrawal event, got: {withdraw_note}"
    );
}
