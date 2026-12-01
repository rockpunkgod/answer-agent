//! Read a handwritten correction in the same printed row from two independent views.
use crate::{checked_papers::{extend,number,remove,rows,text,truthy},grade_inputs,grade_read::{ordered,Ask},grading,photos::PhotoResult,reading_ink::Frame};
use base64::{engine::general_purpose::STANDARD,Engine};
use image::{GrayImage,Luma,Rgb,RgbImage,imageops};
use serde_json::{Value,json};
use std::{collections::BTreeMap,time::{Duration,Instant}};
const ORIGINAL:&str="只看原图里另外写下的红色手写选项字母。忽略印刷字母和黑笔原选。";
const ISOLATED:&str="图里只有从该题分出来的红笔，在白底上显示为黑色。只读单独写的选项字母。";
const FORMAT:&str="忽略汉字批注、圈、勾和箭头；不解题。返回 JSON {\"letter\":\"A/B/C/D 中的一个，无法确认或有多个就留空\"}。";
pub(crate) fn gray_url(im:&GrayImage)->PhotoResult<String>{
    use turbojpeg::{Compressor,Image,PixelFormat,Subsamp};
    let w=im.width()as usize;
    let mut enc=Compressor::new()?;enc.set_quality(92)?;enc.set_subsamp(Subsamp::Gray)?;
    let result=enc.compress_to_vec(Image{pixels:im.as_raw().as_slice(),width:w,height:im.height()as usize,pitch:w,format:PixelFormat::GRAY})?;
    Ok(format!("data:image/jpeg;base64,{}",STANDARD.encode(result)))
}
fn letter(raw:&str)->PhotoResult<String>{
    let value=grading::response_json(raw)?;let letter=text(&value["letter"]).trim().to_ascii_uppercase();
    Ok(if matches!(letter.as_str(),"A"|"B"|"C"|"D"){letter}else{String::new()})
}
pub fn read(result:&mut Value,image:&RgbImage,mask:&GrayImage,frames:&BTreeMap<i32,Frame>,first_id:usize,ask:&Ask,timeout:Duration,deadline:Option<Instant>)->PhotoResult<()>{
    let mut jobs=Vec::new();let mut ids=BTreeMap::new();let mut next=first_id;
    for (&n,row) in frames{
        let h=(row.bottom-row.top) as u32;let original=imageops::crop_imm(image,0,row.top as u32,image.width(),h).to_image();
        jobs.push((n,"原图",grade_inputs::url(&original,92,1.)?));
        let Some(left)=row.boxes.iter().map(|b|b[0]).min()else{continue};let right=row.boxes.iter().map(|b|b[2]).max().unwrap();
        let mut isolated=GrayImage::from_pixel((right-left)as u32,h,Luma([255]));
        for &[x,y,r,b]in &row.boxes{for yy in y..b{for xx in x..r{if mask.get_pixel(xx as u32,yy as u32)[0]!=0{isolated.put_pixel((xx-left)as u32,(yy-row.top)as u32,Luma([0]));}}}}
        ids.insert(n,(next..next+row.boxes.len()).collect::<Vec<_>>());next+=row.boxes.len();
        jobs.push((n,"分色",gray_url(&isolated)?));
    }
    let read=|(n,view,url):&(i32,&str,String)|{
        let time=deadline.map_or(timeout,|d|timeout.min(d.saturating_duration_since(Instant::now())));
        let prompt=format!("{}{FORMAT}",if *view=="分色"{ISOLATED}else{ORIGINAL});
        let v=if time.is_zero(){None}else{ask(&grade_inputs::messages(&prompt,url),Some("low"),Some(time),1).and_then(|v|letter(&v)).ok()};
        (*n,view.to_string(),v)
    };
    let mut facts=json!({});for(n,k,v)in ordered(&jobs,4,read){facts[n.to_string()][k]=v.into();}
    let mut close=Vec::new();
    for(&n,row)in frames{
        let views=&facts[n.to_string()];if !views.as_object().is_some_and(|v|v.values().any(|l|l=="")&&v.values().any(truthy)){continue}
        let h=row.boxes.iter().map(|b|b[3]-b[1]).max().unwrap_or(0);let w=row.boxes.iter().map(|b|b[2]-b[0]+12).sum::<i32>()+12;
        let mut strip=RgbImage::from_pixel(w as u32,(h+24)as u32,Rgb([255;3]));let mut x=12;
        for &b in &row.boxes{let region=grade_inputs::crop(image,b);imageops::replace(&mut strip,&region,x,12);x+=region.width()as i64+12;}
        close.push((n,"特写",grade_inputs::url(&strip,92,1.)?));
    }
    for(n,k,v)in ordered(&close,4,read){facts[n.to_string()][k]=v.into();}
    apply(result,&facts,&ids);
    result["reading_frame_checked"]=true.into();result["reading_frame_added"]=(next-first_id).into();result["red_marks"]=(next-1).into();Ok(())
}
fn apply(result:&mut Value,facts:&Value,ids:&BTreeMap<i32,Vec<usize>>){
    let table=facts.as_object().unwrap();
    result["frame_read_pending"]=table.values().any(|v|v.as_object().is_some_and(|o|o.values().any(Value::is_null))).into();
    let mut locations:BTreeMap<String,Vec<(usize,usize)>>=BTreeMap::new();
    if let Some(ms)=result["materials"].as_array_mut(){for (mi,m)in ms.iter_mut().enumerate(){
        if !matches!(text(&m["type"]),"阅读理解"|"其他"){continue}
        if let Some(rs)=m["items"].as_array_mut(){for (i,r) in rs.iter_mut().enumerate(){
            let n=number(r);
            if truthy(&r["ids"])&&!table.contains_key(&n)&&!truthy(&r["paired_mark_verified"]){extend(r,&json!({"mark":"看不清","correction":"","ids":[],"evidence":"原编号只指向页眉，题内批改未核实。"}));}
            locations.entry(n).or_default().push((mi,i));
        }}
    }}
    let mut warnings=rows(&result["mark_warnings"]).to_vec();
    for(n,views)in table{
        let Some([(mi,i)])=locations.get(n).map(Vec::as_slice)else{warnings.push(format!("印刷第{n}题旁有独立红笔，原看图记录未能唯一对应这一行。").into());continue};
        let row=&mut result["materials"][*mi]["items"][*i];let values=views.as_object().unwrap();let reads=values.values().filter_map(Value::as_str).filter(|v|!v.is_empty()).collect::<Vec<_>>();
        if truthy(&row["frame_region_ids"])&&values.values().any(Value::is_null)&&reads.iter().all(|l|row["correction"]==**l){continue}
        if reads.len()>=2&&reads.iter().all(|l|*l==reads[0]){
            let letter=reads[0];if !matches!(text(&row["student"]),"A"|"B"|"C"|"D")||row["student"]==letter{extend(row,&json!({"student":"?","original_uncertain":true}));}
            extend(row,&json!({"mark":"错","correction":letter,"ids":[],"paired_mark_verified":false,"frame_region_ids":ids.get(&n.parse().unwrap()),"evidence":format!("印刷第{n}题的独立看图结果一致，红笔写的是 {letter}。")}));remove(row,"correction_unclear");
        }else{remove(row,"frame_region_ids");let note=format!("第{n}题可见红笔，两个视角未能确认订正字母。");extend(row,&json!({"mark":"看不清","correction":"","ids":[],"paired_mark_verified":false,"correction_unclear":true,"evidence":note}));warnings.push(note.into());}
    }
    if !warnings.is_empty(){result["mark_warnings"]=warnings.into();}
    result["frame_readings"]=facts.clone();
}
