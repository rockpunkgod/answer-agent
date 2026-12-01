//! Bind persisted plans to the original messages and keep in-flight results revision scoped.
use super::*;
use crate::{config::{spelling,truthy},cursor::writing_followup as follow,intake_text::question_numbers,planning::{is_objective,is_writing,quoted},service::question_review as scoped,worker::writing};
use answer_vision::{printed_choices,writing::{binding,same}};
use rusqlite::{Connection,params};
use serde_json::json;
pub enum Plan{
    Tasks{tasks:Vec<Value>,missing:String},
    Reply(String),
    Changed,
}
fn stored(db:&Connection,row:&Value,sql:&str,p:impl rusqlite::Params)->Result<bool>{
    let _=row;db.execute(sql,p).map(|v|v!=0).map_err(|e|e.to_string())
}
pub fn bind(ctx:&Review<'_>,q:&mut Value)->Result<Plan>{
    let row=ctx.row;let db=ctx.db;let id=row["id"].as_i64().ok_or("缺少题单编号")?;
    let revision=row["updated_at"].as_f64();
    let read=match &row["plan"]{Value::String(raw)=>serde_json::from_str(raw).unwrap_or_default(),v=>v.clone()};
    let mut tasks=list(&read).to_vec();
    let mut kind=row["kind"].as_str().filter(|v|!v.is_empty()).unwrap_or("其他英语问题").to_string();
    let mut targets=row["targets"].as_str().filter(|v|!v.is_empty()).unwrap_or("全部").to_string();
    let mut context=q["context_plan"].clone();if !context.is_object(){context=json!({});}
    if context.get("catalog_ids").is_none()&&!truthy(&context["manual_kind"])&&truthy(&q["image_catalog"])&&(tasks.iter().any(|t|truthy(&t["images"]))||tasks.is_empty()&&is_objective(&kind)){
        let old=if tasks.is_empty(){vec![json!({"type":kind,"targets":targets,"images":[],"focus":""})]}else{tasks};
        let Some(restored)=legacy::restore(q,&old)else{
            stored(db,row,"UPDATE questions SET status='READY',plan=NULL,next_try_at=0 WHERE id=? AND status='ANSWERING' AND updated_at IS ?",params![id,revision])?;
            return Ok(Plan::Changed)
        };
        tasks=restored;kind=s(&tasks[0],"type").into();
        let mut wanted=BTreeSet::new();let mut used=BTreeSet::new();for t in &tasks{wanted.extend(question_numbers(s(t,"targets")).map_err(|e|e.to_string())?);used.extend(set(&t["images"]));}
        if !wanted.is_empty(){targets=wanted.iter().map(u32::to_string).collect::<Vec<_>>().join(",");}
        let catalog=list(&q["image_catalog"]);context["catalog_ids"]=json!(catalog.iter().map(|p|&p["id"]).collect::<Vec<_>>());
        if scoped::followup_batch(q).is_some(){context["scope"]="all_batch".into();}else if context.get("scope").is_none(){context["scope"]="specific".into();}
        context["source_question_ids"]=json!(catalog.iter().filter(|p|p["image_number"].as_i64().is_some_and(|n|used.contains(&n))).filter_map(|p|p["question_id"].as_i64()).collect::<BTreeSet<_>>());
        if !stored(db,row,"UPDATE questions SET plan=?,context_plan=?,kind=?,targets=? WHERE id=? AND status='ANSWERING' AND updated_at IS ?",params![json!(tasks).to_string(),context.to_string(),kind,targets,id,revision])?{return Ok(Plan::Changed)}
        q["context_plan"]=context.clone();ctx.event("INFO","旧照片计划已按原消息和印刷题面重新定位")?;
    }
    let expanded=tasks.iter().map(|t|printed_choices::bind_gap_options(q,t)).collect::<Vec<_>>();
    if expanded!=tasks{
        if !stored(db,row,"UPDATE questions SET plan=? WHERE id=? AND status='ANSWERING' AND updated_at IS ?",params![json!(expanded).to_string(),id,revision])?{return Ok(Plan::Changed)}
        tasks=expanded;
    }
    if tasks.iter().any(|t|truthy(&t["unit"]["paired_from"]["delivered"])){
        let repeat=yes(r"(?:重新|再帮我|再给我|再)(?:批改|批|改|评)",&writing::words(q));let units=tasks.iter().map(|t|t["unit"].clone()).collect::<Vec<_>>();
        let covered=if repeat{BTreeSet::new()}else{follow::already_repaired(db,row,&units,false).map_err(|e|e.to_string())?};
        if !covered.is_empty(){
            if let Some(all)=q["context_plan"]["writing_units"].as_array_mut(){for i in &covered{let old=&units[*i];for u in all.iter_mut().filter(|u|u["origin"]==old["origin"]&&u["unit"]==old["unit"]){u["status"]="already_reviewed".into();}}}
            tasks=tasks.into_iter().enumerate().filter(|(i,_)|!covered.contains(i)).map(|(_,v)|v).collect();
            if tasks.is_empty(){stored(db,row,"UPDATE questions SET status='IGNORED',reason=? WHERE id=? AND status='ANSWERING' AND updated_at IS ?",params!["同一篇的补充批改已经安排或送达",id,revision])?;return Ok(Plan::Changed)}
            kind=s(&tasks[0],"type").into();targets=s(&tasks[0],"targets").into();
        }
        for t in &mut tasks{if let Some(u)=t.get_mut("unit"){follow::refresh_delivered(db,row,u).map_err(|e|e.to_string())?;}}
    }
    let mut missing=String::new();
    if truthy(&context["writing_missing"])&&!spelling(&context["writing_missing"]).starts_with("请补发图片")&&writing::current_photos(q).iter().all(|p|same::source_photo(p)){
        missing=binding::missing_draft_request(list(&context["writing_units"]),&writing::words(q));
    }
    if tasks.is_empty()&&!missing.is_empty(){return Ok(Plan::Reply(missing))}
    if tasks.len()<=1&&!tasks.iter().any(|t|truthy(&t["unit"])){
        let mut t=tasks.pop().unwrap_or_else(||json!({"type":kind,"targets":targets,"images":[],"focus":""}));t["type"]=kind.as_str().into();tasks=vec![t];
    }
    let previous_count = tasks.len();
    tasks=quoted::resolve(q,tasks)?;
    if tasks.len() < previous_count
        && let [task] = tasks.as_slice()
        && task["type"] == "阅读理解"
        && truthy(&task["quoted_reading"])
        && !stored(db, row, "UPDATE questions SET plan=?,kind=?,targets=? WHERE id=? AND status='ANSWERING' AND updated_at IS ?",
            params![json!(tasks).to_string(),"阅读理解",s(task,"targets"),id,revision])?
    {
        return Ok(Plan::Changed);
    }
    if matches!(s(&context,"scope"),"specific"|"new")&&!truthy(&context["manual_kind"])&&!truthy(&q["resend"]){
        tasks=scoped::restrict_named_tasks(&tasks,&scoped::named_only_numbers(q));tasks=scoped::respect_numbered_questions(q,&tasks,&evidence::VERIFIED);
    }
    if tasks.len()==1&&context["manual_kind"]==kind{tasks[0]["type"]=kind.into();}
    if tasks.iter().any(|t|is_writing(s(t,"type"))&&!truthy(&t["unit"])&&t.get("writing_sources").is_none()){
        let ids=list(&context["source_question_ids"]).iter().filter_map(Value::as_i64).collect::<Vec<_>>();
        binding::bind_writing_tasks(q,&mut tasks,context["scope"].as_str().unwrap_or("specific"),&ids,|q|writing::request_parts(q).into_iter().cloned().collect());
    }
    let mut recovered = BTreeSet::new();
    for task in &mut tasks {
        if answer_vision::writing::followup::restore(q, task) {
            recovered.extend(task["_writing_followup_source"].as_i64());
        }
    }
    if !recovered.is_empty() {
        recovered.extend(set(&context["source_question_ids"]));
        recovered.insert(id);
        context["source_question_ids"] = json!(recovered);
        if context["scope"] == "new" { context["scope"] = "specific".into(); }
        context["catalog_ids"] = json!(list(&q["image_catalog"]).iter().map(|p| &p["id"]).collect::<Vec<_>>());
        if !stored(db, row, "UPDATE questions SET plan=?,context_plan=? WHERE id=? AND status='ANSWERING' AND updated_at IS ?", params![json!(tasks).to_string(), context.to_string(), id, revision])? {
            return Ok(Plan::Changed);
        }
        q["context_plan"] = context;
    }
    Ok(Plan::Tasks{tasks,missing})
}
