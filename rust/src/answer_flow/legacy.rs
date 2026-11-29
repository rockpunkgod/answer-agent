//! Resolve relative page numbers from plans created before immutable catalogues existed.
use super::*;
use crate::{config::truthy,intake_text,materials::fingerprint,service::question_review::{bind_marked_tasks,followup_batch,paper_marks}};
use serde_json::json;
use std::collections::HashMap;
fn named(t:&str)->BTreeSet<u32>{intake_text::question_numbers(t).unwrap_or_default()}
fn own_words(q:&Value,student_only:bool)->String{list(&q["parts"]).iter().filter(|p|p["kind"]=="text"&&if student_only{p["role"]=="student"}else{p["role"]!="context"}).map(|p|p.get("student_text").unwrap_or(&p["text"]).as_str().unwrap_or("")).collect::<Vec<_>>().join(" ")}
fn one_followup(q:&Value,t:&Value)->Option<Value>{
    let wanted=named(s(t,"targets"));if t["type"]!="语法填空"||truthy(&t["material"])||wanted.len()!=1{return None}
    let w=own_words(q,true);if named(&w)!=wanted||!intake_text::settled_numbers(&w).ok()?.is_empty()||yes(r"(?:另[一外]|换|别的|其他).{0,4}[篇张卷图]|第.{1,3}[张页]",&w){return None}
    if list(&q["parts"]).iter().filter(|p|p["role"]=="student").any(|p|truthy(&p["quoted"])||intake_text::quoted_text(s(p,"text")).unwrap_or(false)){return None}
    let catalog=list(&q["image_catalog"]);let id=catalog.first()?["question_id"].as_i64()?;if catalog.iter().any(|p|p["question_id"]!=id){return None}
    if q["id"]!=id&&!list(&q["history"]).iter().any(|h|h["id"]==id&&h["status"]=="SENT"){return None}
    let (image,title)=crate::brain::blanks::unique_reviewed_blank(catalog,*wanted.first()?)?;
    let relative=list(&t["images"]);if !relative.is_empty()&&(!relative.iter().all(|v|v.as_u64().is_some_and(|n|n>0&&n<=catalog.len()as u64))||!relative.iter().any(|v|catalog[v.as_u64().unwrap()as usize-1]["image_number"]==image)){return None}
    let mut result=t.clone();result["images"]=json!([image]);result["material"]=title.into();Some(result)
}
fn cloze_numbers(text:&str)->BTreeSet<u32>{
    let short=rx(r"(?<!\d)\d{1,2}\s*[.．、]?\s*A\s*[.．、]\s*[A-Za-z-]+(?: +[A-Za-z-]+){0,2}\s+B\s*[.．、]\s*[A-Za-z]");
    if short.find_iter(text).take(2).count()<2&&!yes("从每题所给|四个选项中选出",text){return BTreeSet::new()}
    let numbers=rx(r"(?<!\d)(\d{1,2})\s*[.．、]?\s*A\s*[.．、]\s*[a-zA-Z]").captures_iter(text).flatten().filter_map(|m|m[1].parse().ok()).collect::<BTreeSet<u32>>();
    if numbers.len()<3{return BTreeSet::new()}(*numbers.first().unwrap()..=*numbers.last().unwrap()).filter(|n|yes(&format!(r"(?<!\d){n}(?!\d)"),text)).collect()
}
pub fn restore(q:&Value,tasks:&[Value])->Option<Vec<Value>>{
    if let [t]=tasks&&let Some(v)=one_followup(q,t){return Some(vec![v])}
    let batch=followup_batch(q);let id=batch.or(q["id"].as_i64())?;
    let pages=list(&q["image_catalog"]).iter().filter(|p|p["question_id"]==id).collect::<Vec<_>>();if pages.is_empty(){return None}
    let mut mapped=vec![];let mut pictures=vec![];
    for t in tasks{
        let old=list(&t["images"]);if old.is_empty()&&tasks.len()==1&&t["type"]=="完形填空"{
            let mut c=t.clone();c["images"]=json!(pages.iter().map(|p|&p["image_number"]).collect::<Vec<_>>());
            answer_vision::photo_fragments::bind_cloze_pages(q,std::slice::from_mut(&mut c),|t|named(t).into_iter().map(|n|n as i32).collect());
            let wanted=named(s(t,"targets"));let checked=cloze::reviewed_items(q,&c);
            if !wanted.is_empty()&&wanted.iter().all(|n|checked.get(n.to_string()).is_some()){return Some(vec![c])}
        }
        if old.is_empty(){return None}
        let mut selected=vec![];for v in old{let n=v.as_u64()?.checked_sub(1)?;selected.push(*pages.get(n as usize)?);}
        let mut result=t.clone();result["images"]=json!(selected.iter().map(|p|&p["image_number"]).collect::<Vec<_>>());mapped.push(result);pictures.push(selected);
    }
    let w=own_words(q,false);let settled=intake_text::settled_numbers(&w).ok()?.into_iter().map(i64::from).collect();
    let marked=bind_marked_tasks(q,&mapped,&settled,batch);
    let titles=pages.iter().filter_map(|p|fingerprint(p)).flat_map(|d|paper_marks(&d)).map(|m|s(m,"material")).collect::<BTreeSet<_>>();
    if marked!=mapped&&marked.iter().all(|t|t["type"]=="语法填空"&&titles.contains(s(t,"material"))){return Some(marked)}
    let mut result=vec![];
    for ((t,bound),selected)in tasks.iter().zip(mapped).zip(pictures){
        let wanted=named(s(t,"targets"));if wanted.is_empty(){return None}let kind=s(t,"type");let title=s(t,"material");
        if kind=="七选五"{let sheet=evidence::matched_gap_sheet(&selected)?;if !wanted.iter().all(|n|sheet["blanks"].get(n.to_string()).is_some()){return None}result.push(bound);continue}
        let mut groups:Vec<((String,String,i64),Vec<u32>)>=vec![];
        for n in wanted{
            let mut found=HashMap::new();
            for p in &pages{let path=s(p,"image_path");if path.is_empty(){continue}let image=p["image_number"].as_i64()?;let raw=s(p,"text");
                let binding=if kind=="阅读理解"{
                    let pat=rx(&format!(r"(?i)(?<!\d){n}(?!\d)\s*[.．)、]?\s*((?:What|Which|Why|How|Who|Where|When)\b[^?\n]{{4,165}}\?)"));pat.captures(raw).ok().flatten().map(|m|(kind.to_owned(),m[1].to_owned()))
                }else if kind=="完形填空"&&cloze_numbers(raw).contains(&n){Some((kind.into(),title.into()))}
                else if matches!(kind,"语法填空"|"应用文"){
                    if kind=="应用文"&&(!named(&w).contains(&n)||yes("作文|写作|写信",&w)){continue}
                    let anchors=evidence::grammar_blank_evidence(&json!([p]),&json!([]),&json!([image]),&BTreeSet::from([n.to_string()]),title);
                    truthy(&anchors[n.to_string()]["verified"]).then(||("语法填空".into(),title.into()))
                }else{None};
                if let Some((k,m))=binding{found.insert(path,(k,m,image));}
            }
            if found.len()!=1{return None}let key=found.into_values().next()?;
            if let Some((_,ns))=groups.iter_mut().find(|(k,_)|*k==key){ns.push(n)}else{groups.push((key,vec![n]))}
        }
        for((typ,material,number),ns)in groups{let mut t=t.clone();t["type"]=typ.into();t["material"]=material.into();t["images"]=json!([number]);t["targets"]=ns.iter().map(u32::to_string).collect::<Vec<_>>().join(",").into();result.push(t);}
    }
    (!result.is_empty()).then_some(result)
}
