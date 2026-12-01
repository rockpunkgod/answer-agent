use super::*;
#[cfg(feature="native-ocr")]
use std::path::Path;
#[cfg(feature="native-ocr")]
pub(super) fn with_engine<T>(f:impl FnOnce(&mut answer_vision::detector::PageOcr)->Result<T>)->Result<T>{
 use answer_vision::detector::PageOcr;
 use std::sync::Mutex;
 static OCR:Mutex<Option<PageOcr>>=Mutex::new(None);let mut engine=OCR.lock().unwrap_or_else(|e|e.into_inner());
 if engine.is_none(){let exe=std::env::current_exe().map_err(|e|e.to_string())?;let(rt,models)=crate::service::ocr_files(&exe);*engine=Some(PageOcr::open(&rt,&models).map_err(|e|e.to_string())?);}
 f(engine.as_mut().unwrap())
}
#[cfg(feature="native-ocr")]
pub(super) fn photo_rows(photo:&Value,size:u32,tight:bool)->Result<(u32,Vec<answer_vision::detector::Row>)>{use std::{collections::VecDeque,sync::Mutex};use answer_vision::detector::Row;type Entry=(String,u32,bool,(u32,Vec<Row>));static CACHE:Mutex<VecDeque<Entry>>=Mutex::new(VecDeque::new());
 let path=Path::new(s(photo,"image_path"));let key=fingerprint(photo).ok_or("无法读取原图")?;if let Some(entry)=CACHE.lock().unwrap_or_else(|e|e.into_inner()).iter().find(|v|v.0==key&&v.1==size&&v.2==tight){return Ok(entry.3.clone())}
 let v=with_engine(|ocr|{let img=answer_vision::photos::load(path).map_err(|e|e.to_string())?;let(_,page)=ocr.upright(&img).map_err(|e|e.to_string())?;let page=answer_vision::photos::thumbnail(&page,size);let rows=ocr.rows(&page,tight,tight).map_err(|e|e.to_string())?;Ok((page.width(),rows))})?;
 let mut cache=CACHE.lock().unwrap_or_else(|e|e.into_inner());if cache.len()>=12{cache.pop_front();}cache.push_back((key,size,tight,v.clone()));Ok(v)
}
pub(super) fn printed_line_order(passage:&str,p:&Value)->String{
 #[cfg(feature="native-ocr")] {
 let Ok((width,rows))=photo_rows(p,2200,false)else{return passage.into()};let english=|s:&str|words(r"[A-Za-z]+(?:['’][A-Za-z]+)?",s).len();let plain=passage.split_whitespace().collect::<Vec<_>>().join(" ");
 let rows:Vec<_>=rows.iter().filter(|(_,t,s)|*s>0.5&&plain.contains(&t.split_whitespace().collect::<Vec<_>>().join(" "))&&english(t)>=2).collect();let mut longs:Vec<_>=rows.iter().filter(|(_,t,_)|english(t)>=6).map(|(b,_,_)|b[0]).collect();if longs.len()<5{return passage.into()}longs.sort_unstable();let mid=longs.len()/2;let left=if longs.len()%2==0{(longs[mid-1]+longs[mid])as f64/2.0}else{longs[mid]as f64};let belongs=|x:i32|(f64::from(x)-left).abs()<width as f64*0.09;if (longs.iter().filter(|x|belongs(**x)).count()as f64)<0.9*longs.len()as f64{return passage.into()}
 let mut own=rows.into_iter().filter(|(b,_,_)|belongs(b[0])).collect::<Vec<_>>();own.sort_by_key(|(b,_,_)|(b[1]+b[3],b[0]));let pos=|s:&str|plain.find(s).map(|n|n as i64).unwrap_or(-1);
 if own.windows(2).any(|p|pos(&p[0].1)>pos(&p[1].1)){let text=own.iter().map(|r|r.1.as_str()).collect::<Vec<_>>().join("\n");if (english(&text)as f64)>=0.82*english(passage)as f64{return text}}
 }#[cfg(not(feature="native-ocr"))]let _=p;
 passage.into()
}
pub(super) fn reading_blocks(q:&Value,t:&Value)->Result<Vec<Value>>{
 #[cfg(feature="native-ocr")] {with_engine(|ocr|Ok(crate::brain::paper::reading_passages(ocr,q,t))).or_else(|_|Ok(vec![]))}
 #[cfg(not(feature="native-ocr"))] {let _=(q,t);Ok(vec![])}
}

