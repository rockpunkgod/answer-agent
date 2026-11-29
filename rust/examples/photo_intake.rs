//! Original-recovery operations on an explicitly disposable copy of the business database.
#[cfg(all(windows,feature="native-ocr"))]
fn main()->Result<(),Box<dyn std::error::Error+Send+Sync>>{
    use answer_autopilot::cursor::{delivery,photo_intake::{self,Photos}};use answer_vision::photos;use image::RgbImage;use rusqlite::Connection;use serde_json::{Value,json};use sha2::{Sha256,Digest};
    use std::{io::{self,Write,BufRead},path::{Path,PathBuf}};
    struct Port{sources:Value,texts:Value}
    impl Photos for Port{
        fn find(&mut self,im:&RgbImage)->Option<PathBuf>{self.sources[format!("{:x}",Sha256::digest(im.as_raw()))].as_str().map(PathBuf::from)}
        fn retain(&mut self,_:&Connection,_:&str,p:&Path,_:&Path)->delivery::Result<Option<PathBuf>>{Ok(p.is_file().then(||p.to_owned()))}
        fn text(&mut self,p:&Path)->delivery::Result<String>{Ok(self.texts[p.to_string_lossy().as_ref()].as_str().unwrap_or_default().into())}
    }
    let mut out=io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines(){let v:Value=serde_json::from_str(&line?)?;
        let path=|k:&str|Path::new(v[k].as_str().unwrap());
        let answer=match v["op"].as_str().unwrap(){
            "preview"=>{let im=photos::load(path("window"))?;let thumb=photos::load(path("thumb"))?;
                json!(photo_intake::preview_photo(&im,&thumb)?.map(|p|format!("{:x}",Sha256::digest(p.as_raw()))))}
            "cached"=>{let dir=path("dir");if !dir.join("test-owned").is_file(){return Err("temporary DB required".into())}
                let mut db=Connection::open(dir.join("rust.db"))?;let mut port=Port{sources:v["sources"].clone(),texts:v["texts"].clone()};
                let pending=photo_intake::cached_pending(&mut db,v["group"].as_str().unwrap(),v["since"].as_str().unwrap(),dir,&dir.join("thumbs"),&mut port)?;
                json!(pending.iter().map(|p|json!([p.row["id"],p.upgrading])).collect::<Vec<_>>())}
            _=>return Err("unexpected action".into())
        };serde_json::to_writer(&mut out,&answer)?;writeln!(out)?;out.flush()?;
    }Ok(())
}
#[cfg(not(all(windows,feature="native-ocr")))]
fn main(){panic!("requires native-ocr on Windows")}

