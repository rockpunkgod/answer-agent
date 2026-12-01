#[cfg(feature="native-ocr")]
fn main()->Result<(),Box<dyn std::error::Error>>{
    use answer_autopilot::worker::search_native::{self as search,provider,journal};
    use serde_json::{json,Value};
    use std::{fs,io::{self,BufRead},path::Path};
    for line in io::stdin().lock().lines(){
        let job:Value=serde_json::from_str(&line?)?;
        let output=match job["action"].as_str().unwrap(){
            "project"=>{let data:Value=serde_json::from_slice(&fs::read(job["path"].as_str().unwrap())?)?;
                let mut record=json!({});provider::project(&mut record,&data,data["metadata"]["imageSha256"].as_str().unwrap())?;record},
            "keywords"=>{let(school,tags,title,phrase)=search::keywords(job["raw"].as_str().unwrap_or(""),job["second"].as_str().unwrap_or(""));
                json!([school,tags,title,phrase,search::search_query(&title,&phrase,&school)])},
            "revision"=>json!(search::keyword_budget_revision(&job["question"],&serde_json::from_value::<Vec<i64>>(job["wanted"].clone())?)),
            "links"=>json!(search::candidate_links(job["parts"].as_array().unwrap())),
            "once"=>{let raw=fs::read(job["path"].as_str().unwrap())?;let upload=answer_vision::upload::fit_for_upload(&raw,1600,1_000_000).map_err(|e|e.to_string())?;
                let actual=journal::call_once(Path::new(job["dir"].as_str().unwrap()),&upload,job["cached_only"].as_bool().unwrap(),|_|{
                    if let Some(p)=job["receipt"].as_str(){serde_json::from_slice(&fs::read(p).map_err(|e|e.to_string())?).map_err(|e|e.to_string())}else{Err("offline input missing".into())}
                });
                match actual{Ok((_,proof))=>proof,Err(e)=>json!({"error":e})}},
            _=>return Err("unknown operation".into())
        };println!("{output}");
    }Ok(())
}
#[cfg(not(feature="native-ocr"))]
fn main(){panic!("requires native OCR")}
