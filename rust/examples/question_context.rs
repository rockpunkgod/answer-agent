use answer_autopilot::{config::Settings,question_context::before_photo_reviews,store::{Store,rows}};
use serde_json::json;
use std::{env,path::PathBuf,io::{self,BufRead}};

fn main()->Result<(),Box<dyn std::error::Error>>{
    let path=PathBuf::from(env::args_os().nth(1).ok_or("missing frozen data directory")?);
    let settings=Settings::load(&path);
    let store=Store::open(&path.join("autopilot.db"))?;
    for line in io::stdin().lock().lines(){
        let id:i64=line?.parse()?;
        let row=rows(store.connection(),"SELECT * FROM questions WHERE id=?",[id])?.pop().ok_or("missing ticket")?;
        let value=before_photo_reviews(&store,&row,settings.values["self_display_name"].as_str().unwrap_or(""),settings.values["max_message_chars"].as_i64().unwrap_or(1500))?;
        println!("{}",json!({"history":value.history,"parts":value.parts,"pictures":value.catalog,"context":value.plan,"own_ids":value.own_ids}));
    }
    Ok(())
}
