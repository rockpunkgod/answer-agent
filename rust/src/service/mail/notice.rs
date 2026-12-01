use super::*;

fn sender(c: &Settings) -> &str {
    setting(c, "mail_address")
}
fn secret(c: &Settings) -> String {
    fs::read_to_string(c.home.join("mail.key"))
        .unwrap_or_default()
        .trim()
        .to_owned()
}
fn server(c: &Settings) -> Option<(String, u16)> {
    let domain = sender(c)
        .rsplit_once('@')
        .map(|(_, d)| d.to_lowercase())
        .unwrap_or_default();
    let preset = &RULES["PRESETS"][domain];
    let configured = setting(c, "mail_smtp_host");
    let host = if configured.is_empty() {
        preset.get(0)?.as_str()?
    } else {
        configured
    };
    let port = c.values["mail_smtp_port"]
        .as_i64()
        .filter(|v| *v > 0)
        .or_else(|| (preset[0] == host).then(|| preset[1].as_i64()).flatten())
        .unwrap_or(465);
    Some((host.into(), port as u16))
}
fn recipients(c: &Settings) -> Vec<&str> {
    let mut rcpts: Vec<_> = setting(c, "mail_notice_to")
        .split(|ch: char| ch.is_whitespace() || ",，;；".contains(ch))
        .filter(|v| !v.is_empty())
        .collect();
    if rcpts.is_empty() {
        rcpts.push(sender(c))
    }
    rcpts
}
fn send(c: &Settings, subject: &str, body: &str) -> Result<(), String> {
    let (host, port) = server(c).ok_or("没有发信服务器")?;
    let creds = Credentials::new(sender(c).into(), secret(c));
    let transport = if port == 465 {
        SmtpTransport::relay(&host)
    } else {
        SmtpTransport::starttls_relay(&host)
    }
    .map_err(|e| e.to_string())?
    .port(port)
    .timeout(Some(Duration::from_secs(30)))
    .credentials(creds)
    .build();
    let mut message = Message::builder()
        .from(Mailbox::new(
            Some("Answer Autopilot".into()),
            sender(c).parse().map_err(|_| "邮箱地址格式不对")?,
        ))
        .subject(subject);
    for r in recipients(c) {
        message = message.to(r.parse().map_err(|_| "邮箱地址格式不对")?);
    }
    let mail = message
        .header(lettre::message::header::ContentType::TEXT_PLAIN)
        .body(body.to_owned())
        .map_err(|e| e.to_string())?;
    transport.send(&mail).map_err(|e| {
        let code = e.status().map(|c| c.to_string()).unwrap_or_default();
        if ["530", "534", "535"].contains(&code.as_str()) {
            format!(
                "邮箱拒绝登录：请确认填的是{}，不是登录密码",
                RULES["CODE_NAMES"][&host]
                    .as_str()
                    .unwrap_or("邮箱的授权码或应用专用密码，并已在邮箱设置里开启 SMTP")
            )
        } else if e.is_timeout() {
            format!("连不上发信服务器 {host}（TimeoutError）")
        } else if e.is_client() && e.to_string().to_lowercase().contains("starttls") {
            format!("{host} 不支持加密连接，没有发送；请换成 465 端口或这个邮箱给的加密端口")
        } else {
            limit(&format!("SMTPException: {e}"), 300)
        }
    })?;
    Ok(())
}
fn elapsed(t: Instant) -> f64 {
    (t.elapsed().as_secs_f64() * 10.).round_ties_even() / 10.
}
pub fn test(c: &Settings) -> Result<Value, ApiError> {
    if sender(c).is_empty() {
        return Err(ApiError::bad("请先填写发信邮箱并保存设置"));
    }
    if server(c).is_none() {
        return Err(ApiError::bad(
            "这个邮箱没有内置的发信服务器，请填写 SMTP 服务器并保存设置",
        ));
    }
    if secret(c).is_empty() {
        return Err(ApiError::bad("请先保存授权码 / 应用专用密码"));
    }
    let start = Instant::now();
    match send(
        c,
        "Answer Autopilot 测试邮件",
        "这是提醒邮件的测试邮件。开启后，程序拿不准（警告）或出错（报错）时发邮件，每条写清发生了什么、在哪一步、可能原因、怎么查、怎么修。\n",
    ) {
        Ok(()) => Ok(json!({"ok":true,"to":recipients(c),"seconds":elapsed(start)})),
        Err(e) => Ok(json!({"ok":false,"error":e,"seconds":elapsed(start)})),
    }
}
fn save(db: &Connection, key: &str, v: &Value) -> rusqlite::Result<()> {
    db.execute(
        "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        params![key, v.to_string()],
    )?;
    Ok(())
}
fn empty() -> Value {
    json!({"items":[],"tries":0,"next":0})
}
pub fn tick(
    c: &Settings,
    db: &mut Connection,
    now: f64,
    deliver: &mut dyn FnMut(&Settings, &str, &str) -> Result<(), String>,
    build: &str,
) -> Result<usize, ApiError> {
    if !(truthy(&c.values["mail_notice_enabled"])
        && !sender(c).is_empty()
        && !secret(c).is_empty()
        && server(c).is_some())
    {
        db.execute(
            "DELETE FROM kv WHERE key IN ('mail_notice:event','mail_notice:pending')",
            [],
        )?;
        return Ok(0);
    }
    let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    let Some(cursor) = kv(&tx, "mail_notice:event")?.and_then(|v| v.as_i64()) else {
        let last = tx.query_row("SELECT COALESCE(MAX(id),0) FROM events", [], |r| {
            r.get::<_, i64>(0)
        })?;
        save(&tx, "mail_notice:event", &json!(last))?;
        tx.commit()?;
        return Ok(0);
    };
    let mut pending = kv(&tx, "mail_notice:pending")?
        .filter(|p| truthy(p))
        .unwrap_or_else(empty);
    let mut quiet = kv(&tx, "mail_notice:quiet")?
        .filter(|p| p.is_object())
        .unwrap_or_else(|| json!({}));
    let events = rows(
        &tx,
        "SELECT id,at,level,text,question_id FROM events WHERE id>? AND level IN ('WARN','ERROR') ORDER BY id LIMIT 500",
        [cursor],
    )?;
    for v in &events {
        let cty = classify(s(v, "level"), s(v, "text"));
        let l = s(cty, "level");
        let n = number(v);
        if !(l == "ERROR" || (l == "WARN" && c.values["mail_min_level"] != "ERROR")) {
            continue;
        }
        let key = format!(
            "{}:{}",
            s(cty, "code"),
            n.as_i64().map(|x| x.to_string()).unwrap_or_default()
        );
        if now - quiet[&key].as_f64().unwrap_or_default() < 3600. {
            continue;
        }
        quiet[&key] = json!(now);
        pending["items"]
            .as_array_mut()
            .ok_or_else(|| ApiError::bad("提醒邮件队列格式不对"))?
            .push(item(v, cty, now));
    }
    if let Some(last) = events.last() {
        quiet
            .as_object_mut()
            .unwrap()
            .retain(|_, v| v.as_f64().is_some_and(|t| now - t < 3600.));
        save(&tx, "mail_notice:quiet", &quiet)?;
        save(&tx, "mail_notice:event", &last["id"])?;
        save(&tx, "mail_notice:pending", &pending)?;
    }
    tx.commit()?;
    let items = pending["items"]
        .as_array()
        .ok_or_else(|| ApiError::bad("提醒邮件队列格式不对"))?;
    if items.is_empty()
        || now
            - items
                .iter()
                .filter_map(|i| i["queued"].as_f64())
                .fold(f64::INFINITY, f64::min)
            < 30.
        || pending["next"].as_f64().unwrap_or(0.) > now
    {
        return Ok(0);
    }
    let count = items.len();
    let (subject, body) = compose(c, db, items, build)?;
    let result = deliver(c, &subject, &body);
    let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    let sent = match result {
        Ok(()) => {
            if kv(&tx, "mail_notice:error")?.is_some_and(|v| truthy(&v)) {
                tx.execute("DELETE FROM kv WHERE key='mail_notice:error'", [])?;
                event(&tx, "INFO", "提醒邮件恢复正常")?
            }
            save(&tx, "mail_notice:pending", &empty())?;
            count
        }
        Err(reason) => {
            let tries = pending["tries"].as_u64().unwrap_or_default() + 1;
            pending["tries"] = json!(tries);
            if kv(&tx, "mail_notice:error")?.as_ref() != Some(&json!(reason)) {
                save(&tx, "mail_notice:error", &json!(reason))?;
                event(
                    &tx,
                    "WARN",
                    &format!("提醒邮件没发出去，稍后重试：{reason}"),
                )?
            }
            if tries >= 8 {
                event(
                    &tx,
                    "WARN",
                    &format!("提醒邮件重试 {tries} 次仍未发出，这 {count} 条不再发"),
                )?;
                pending = empty();
            } else {
                pending["next"] =
                    json!(now + (30u64 * 2u64.pow(tries.saturating_sub(1) as u32)).min(600) as f64)
            }
            save(&tx, "mail_notice:pending", &pending)?;
            0
        }
    };
    tx.commit()?;
    Ok(sent)
}
pub(crate) fn start(c: &Settings, control: Arc<Control>) -> Result<JoinHandle<()>, String> {
    let home = c.home.clone();
    let mut db = Connection::open(home.join("autopilot.db")).map_err(|e| e.to_string())?;
    db.busy_timeout(Duration::from_secs(30))
        .map_err(|e| e.to_string())?;
    thread::Builder::new()
        .name("mail-notice".into())
        .spawn(move || {
            let log = Log::new(&home);
            while !control.wait_for_stop(Duration::from_secs(10)) {
                match tick(
                    &Settings::load(&home),
                    &mut db,
                    Utc::now().timestamp_micros() as f64 / 1e6,
                    &mut send,
                    &build(),
                ) {
                    Err(e) => log.write(
                        "WARNING",
                        "mail-notice",
                        &format!("mail notice: {}", e.message),
                    ),
                    Ok(n) if n != 0 => log.write(
                        "INFO",
                        "mail-notice",
                        &format!("mail notice: sent {n} alerts"),
                    ),
                    _ => {}
                }
            }
        })
        .map_err(|e| e.to_string())
}
