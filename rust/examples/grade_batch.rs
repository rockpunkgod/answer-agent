//! Exercise the worker's normal multi-picture grade with a private cache and an offline transport.
#[cfg(feature="native-ocr")]
fn main()->Result<(),Box<dyn std::error::Error>>{
    use answer_autopilot::{config::Settings,worker::grade};
    use answer_vision::{grade_page::Grader,detector::PageOcr};
    use serde_json::{Value,json};
    use std::{env,fs,io::{self,BufRead},path::PathBuf,time::Duration};
    let paths=env::args_os().skip(1).map(PathBuf::from).collect::<Vec<_>>();
    let [home,bundle,library,models]=paths.as_slice()else{return Err("expected private data and model paths".into())};
    let settings=Settings::load(home);let verified=serde_json::from_slice(&fs::read(bundle.join("verified_papers.json"))?)?;let cloze=serde_json::from_slice(&fs::read(bundle.join("cloze_transcripts.json"))?)?;
    let mut ocr=PageOcr::open(library,models).map_err(|e|e.to_string())?;
    let fail=|_:&Value,_:Option<&str>,_:Option<Duration>,_:u32|->answer_vision::photos::PhotoResult<String>{panic!("offline grade attempted an external call")};
    let g=Grader{home,model:settings.values["u2_model"].as_str().unwrap(),timeout:Duration::from_secs(30),has_key:false,max_attempts:settings.values["max_attempts"].as_u64().unwrap_or(4),verified:&verified,cloze:&cloze,ask:&fail,warn:&|_|{}};
    for line in io::stdin().lock().lines(){
        let q:Value=serde_json::from_str(&line?)?;
        let v=grade::run_with(&mut ocr,&q,true,&g,None,library,models);
        println!("{}",json!(v));
    }
    Ok(())
}
#[cfg(not(feature="native-ocr"))]
fn main(){std::process::exit(2)}
