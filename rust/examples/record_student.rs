use answer_autopilot::intake::{StudentMessage,record_student};
use answer_autopilot::store::Store;
use serde_json::Value;
use std::io::{self,BufRead};
use std::path::PathBuf;
fn main()->Result<(),Box<dyn std::error::Error>>{
    let path=PathBuf::from(std::env::args_os().nth(1).ok_or("missing isolated database")?);
    let mut store=Store::open(&path)?;
    for line in io::stdin().lock().lines(){
        let v:Value=serde_json::from_str(&line?)?;
        let text=|k:&str|v[k].as_str().unwrap_or("");
        let msg=StudentMessage{group:text("group_name"),sender:text("sender"),kind:text("kind"),
            text:text("text"),image_path:v["image_path"].as_str(),fingerprint:text("fingerprint"),quoted_json:v["quote"].as_str()};
        let (qid,mid)=record_student(store.connection_mut(),&msg,v["local_intent"].as_bool().unwrap_or(false),
            v["now"].as_f64().ok_or("missing clock")?,text("seen_at"))?;
        println!("[{qid},{mid}]");
    }
    Ok(())
}
