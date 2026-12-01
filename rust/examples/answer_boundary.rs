//! Internal offline verifier. Print hashes of prepared messages without a transport.
#[cfg(feature="native-ocr")]
fn main()->Result<(),Box<dyn std::error::Error>>{
    use answer_autopilot::{brain::conversation::conversation,config::Settings,model_prompts::AnswerPrompts,question_payload::question_payload,store::{Store,rows}};
    use answer_vision::detector::PageOcr;
    use serde_json::{Value,json};use sha2::{Sha256,Digest};
    use std::{env,fs,path::PathBuf,io::{self,BufRead}};
    let paths=env::args_os().skip(1).map(PathBuf::from).collect::<Vec<_>>();
    let [home,thumbs,bundle,library,models]=paths.as_slice()else{return Err("expected resource paths".into())};
    let settings=Settings::load(home);let db=Store::open(&home.join("autopilot.db"))?;
    let verified=serde_json::from_slice(&fs::read(bundle.join("verified_papers.json"))?)?;
    let cloze=serde_json::from_slice(&fs::read(bundle.join("cloze_transcripts.json"))?)?;
    let mut prompts=AnswerPrompts::new(PathBuf::from(settings.values["skill_root"].as_str().unwrap_or_default()),bundle.to_owned());
    let mut ocr=PageOcr::open(library,models).map_err(|e|e.to_string())?;
    for line in io::stdin().lock().lines(){
        let req:Value=serde_json::from_str(&line?)?;let id=req["id"].as_i64().ok_or("missing ticket ID")?;
        let row=rows(db.connection(),"SELECT * FROM questions WHERE id=?",[id])?.pop().ok_or("missing ticket")?;
        let q=question_payload(&db,&row,&settings,thumbs,&mut ocr,&verified,&cloze)?;
        let mut task=req["task"].clone();let i=req["index"].as_u64().unwrap_or(1)as usize;let total=req["total"].as_u64().unwrap_or(1)as usize;
        let out=conversation(&mut ocr,&settings,&mut prompts,&q,&mut task,i,total)?;
        if req["diagnostic"]==true{println!("{}",json!({"messages":out}));continue;}
        let digest=out.iter().map(|v|format!("{:x}",Sha256::digest(serde_json::to_vec(v).unwrap()))).collect::<Vec<_>>();
        println!("{}",json!({"hashes":digest}));
    }Ok(())
}
#[cfg(not(feature="native-ocr"))]
fn main(){std::process::exit(2)}
