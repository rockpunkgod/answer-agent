use answer_vision::{ink,photos};
use serde_json::{Value,json}; use sha2::{Digest,Sha256};
use std::{error::Error,io,path::Path};
fn main()->Result<(),Box<dyn Error+Send+Sync>>{
    let data:Value=serde_json::from_reader(io::stdin().lock())?;
    let mut result=Vec::new();
    let mut ocr=if data["special"]==true{
        Some(answer_vision::detector::PageOcr::open(Path::new(data["runtime"].as_str().unwrap()),Path::new(data["models"].as_str().unwrap()))?)
    }else{None};
    for p in data["photos"].as_array().unwrap(){
        let photo=photos::load(Path::new(p.as_str().unwrap()))?;
        let mut ink=ink::detect(&photo)?;
        if let Some(engine)=ocr.as_mut(){
            let desk=answer_vision::desk::recover(engine,&photo,&mut ink)?.map(|m|{
                let obs:Vec<_>=m.observations.iter().map(|(b,l,s)|json!({"box":b,"letter":l,"stem":s})).collect();
                json!({"excluded":m.excluded,"observations":obs,"boxes":m.boxes})
            });
            let bottom=answer_vision::bottom::find(engine,&photo,&ink)?.map(|c|json!({"number":c.number,"student":c.student,"letter":c.letter,"boxes":c.boxes}));
            result.push(json!([format!("{:x}",Sha256::digest(ink.mask.as_raw())),desk,bottom]));
            continue;
        }
        let boxes=ink::red_marks(&ink.mask)?;
        let (student,marks)=ink::separate(&photo,&ink.mask)?;
        let hash=|s:&[u8]|format!("{:x}",Sha256::digest(s));
        result.push(json!([ink.colour,ink.recovered_sparse,hash(ink.mask.as_raw()),boxes,hash(student.as_raw()),hash(marks.as_raw())]));
    }
    serde_json::to_writer(io::stdout().lock(),&json!(result))?;Ok(())
}
