//! Offline comparison executable. Reads local PNGs, never opens a window or a database.
#[cfg(all(windows,feature="native-ocr"))]
fn main()->Result<(),Box<dyn std::error::Error+Send+Sync>>{
    use answer_autopilot::cursor::{chat::{self,Row},controls::{Layout,Rect},layout,pixels::Pixels};
    use answer_vision::{detector::PageOcr,photos};use image::RgbImage;
    use serde_json::{Value,json};use sha2::{Sha256,Digest};
    use std::{io::{self,BufRead,Write},path::Path};
    let args=std::env::args_os().collect::<Vec<_>>();let mut ocr=PageOcr::open(Path::new(&args[1]),Path::new(&args[2]))?;
    let mut out=io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines(){
        let req:Value=serde_json::from_str(&line?)?;
        let im=photos::load(Path::new(req["file"].as_str().ok_or("file")?))?;
        let (w,h)=im.dimensions();let pixels=Pixels{rgb:im.into_raw(),width:w as usize,height:h as usize,scale_x:1.,scale_y:1.};
        let l=if let Some(bg)=req["background"].as_array(){
            Layout{chat:Rect{left:0,top:0,right:w as i32,bottom:h as i32},background:[bg[0].as_u64().unwrap()as u8,bg[1].as_u64().unwrap()as u8,bg[2].as_u64().unwrap()as u8],header:Rect::default(),sidebar:Rect::default(),composer:Rect::default()}
        }else{layout::detect(&pixels)?};
        let photo_db=&req["photos"];let mut visited=vec![];
        let mut photo=|im:&RgbImage|{let key=format!("{:x}",Sha256::digest(im.as_raw()));visited.push(key.clone());photo_db[&key]==true};
        let check=if photo_db.is_object(){Some(&mut photo as &mut chat::PhotoCheck)}else{None};
        let previous=req["previous"].as_u64().unwrap_or(0)as u8;
        let parsed=if !req["ocr_rows"].is_null(){
            let rows:Vec<Row>=serde_json::from_value(req["ocr_rows"].clone())?;
            let mut name=|im:&RgbImage|{let key=format!("{:x}",Sha256::digest(im.as_raw()));serde_json::from_value(req["names"][key].clone()).ok()};
            chat::parse_rows(&chat::frame_crop(&pixels,l.chat)?,&l,&rows,&mut name,check,previous)?
        }else{chat::parse_chat(&pixels,&l,&mut ocr,check,previous)?};
        let messages=parsed.messages.iter().map(|m|{
            let mut v=m.record();v["thumbnail"]=m.thumb.as_ref().map_or(Value::Null,|im|json!(format!("{:x}",Sha256::digest(im.as_raw()))));v
        }).collect::<Vec<_>>();
        visited.sort();serde_json::to_writer(&mut out,&json!({"messages":messages,"jump":parsed.jump,"unread":parsed.unread_above,"photos":visited}))?;
        writeln!(out)?;out.flush()?;
    }
    Ok(())
}
#[cfg(not(all(windows,feature="native-ocr")))]
fn main(){panic!("build native-ocr on Windows")}

