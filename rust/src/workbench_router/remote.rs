use super::*;
use crate::{cursor::ledger::kv, overview::holder};
use sha2::{Digest, Sha256};

fn code() -> Result<String> {
    loop {
        let mut random = [0u8; 4];
        getrandom::fill(&mut random).map_err(failure)?;
        let n = u32::from_le_bytes(random) & 0x000f_ffff;
        if n < 1_000_000 {
            return Ok(format!("{n:06}"));
        }
    }
}
pub(super) fn action(
    app: &mut Workbench,
    path: &str,
    body: &Value,
    device: &Value,
    rt: &Runtime,
    host: &mut dyn Host,
) -> Result<Value> {
    let who = string(device, "id");
    let now = time(rt);
    let mut act = false;
    let tx = app
        .store
        .connection_mut()
        .transaction_with_behavior(TransactionBehavior::Immediate)?;
    let current = holder(&tx, now)?;
    match path {
        "/api/remote/take" => {
            if truthy(&current) && current["device"] != who {
                return Err(bad(&format!(
                    "“{}”正在操作企业微信窗口",
                    string(&current, "name")
                )));
            }
            let since = current["since"].as_f64().unwrap_or(now);
            put(
                &tx,
                "remote:takeover",
                &json!({"device":who,"name":device["name"],"since":since,"seen":now,"input":now}),
            )?;
            if !truthy(&current) {
                event(
                    &tx,
                    rt,
                    &format!(
                        "“{}”接管企业微信窗口，程序暂停读取和发送（闲置 3 分钟自动交还）",
                        string(device, "name")
                    ),
                    None,
                    None,
                )?
            }
        }
        "/api/remote/release" => {
            let stored = kv(&tx, "remote:takeover")?.unwrap_or_default();
            if stored["device"] == who {
                tx.execute("DELETE FROM kv WHERE key='remote:takeover'", [])?;
                event(
                    &tx,
                    rt,
                    &format!(
                        "“{}”已交还企业微信窗口，程序继续读取和发送",
                        string(&stored, "name")
                    ),
                    None,
                    None,
                )?;
            }
        }
        "/api/remote/input" | "/api/remote/heartbeat" => {
            let typed = path.ends_with("input");
            if truthy(&current) && current["device"] == who {
                let mut v = current;
                v["seen"] = json!(now);
                if typed {
                    v["input"] = json!(now)
                }
                put(&tx, "remote:takeover", &v)?;
                act = typed;
            } else if typed {
                return Err(bad("还没有接管窗口，或接管已到期"));
            }
        }
        "/api/remote/pair-code" => {
            if who != "local" {
                return Err(bad("这个操作只能在电脑上做"));
            }
            let code = code()?;
            let expires = now + 600.;
            put(
                &tx,
                "remote:pairing",
                &json!({"hash":format!("{:x}",Sha256::digest(code.as_bytes())),"expires":expires,"tries":0}),
            )?;
            event(&tx, rt, "生成了手机配对码（10 分钟内有效）", None, None)?;
            tx.commit()?;
            return Ok(json!({"code":code,"expires":expires}));
        }
        _ => {
            if who != "local" {
                return Err(bad("这个操作只能在电脑上做"));
            }
            let id = string(body, "id");
            let mut devices = kv(&tx, "remote:devices")?.unwrap_or_else(|| json!({}));
            if let Some(map) = devices.as_object_mut() {
                map.retain(|_, d| d["id"] != id)
            }
            put(&tx, "remote:devices", &devices)?;
            if kv(&tx, "remote:takeover")?.unwrap_or_default()["device"] == id {
                tx.execute("DELETE FROM kv WHERE key='remote:takeover'", [])?;
            }
            event(&tx, rt, "已移除一台配对的手机", None, None)?;
            tx.commit()?;
            return app.view();
        }
    }
    tx.commit()?;
    let state = remote_state(app.store.connection(), who, now)?;
    if act {
        if !truthy(&state["yielded"]) {
            return Err(bad("程序正在用窗口，做完手上这一步就让出来，请稍等几秒"));
        }
        host.execute(
            HostOperation::RemoteInput,
            &app.settings,
            app.store.connection(),
            body,
        )?;
        return Ok(json!({"ok":true}));
    }
    Ok(state)
}
