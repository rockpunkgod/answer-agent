use super::*;
use crate::{materials::fingerprint,segments,service::question_review::{source_disclosure_parts,summary::{affirmed,answer_words,conclusions,sections}}};
use serde_json::json;
use std::collections::{BTreeMap,HashSet,HashMap};
fn data()->&'static Value{&RULES["cloze_reference"]}
pub fn omara_numbers(q:&Value,t:&Value)->BTreeSet<String>{
 let selected=set(&t["images"]);let photos=list(&q["image_catalog"]).iter().filter(|p|p["image_number"].as_i64().is_some_and(|i|selected.contains(&i))).collect::<Vec<_>>();
 let rules=&RULES["cloze_explanation"];
 if t["type"]!="完形填空"||selected.len()!=1||photos.len()!=1||crate::materials::fingerprint(photos[0]).as_deref()!=rules["OMARA_PHOTO"].as_str(){return BTreeSet::new()}
 let requested=ids(t);let whole=requested.is_empty()&&yes(r"^(?:全部|全篇|整篇|所有)(?:题目?|空)?\z",s(t,"targets").trim());
 number_keys(&rules["_PRINTED_NOTES"]).into_iter().filter(|n|whole||requested.contains(n)).collect()
}
pub fn photographed_options(q:&Value,t:&Value,numbers:&BTreeSet<String>)->Value{
 let mut out=serde_json::json!({});if t["type"]!="完形填空"||!numbers.contains("44")&&!numbers.contains("49"){return out}
 let rows=if !omara_numbers(q,t).is_empty(){[("44",["Then","Thus","Instead","Yet"]),("49",["collapsed","forgot","sighed","froze"])]}
 else{if reference_page(q,t).is_none(){return out}[("44",["rose","fell","slipped","turned"]),("49",["gradually","constantly","suddenly","initially"])]};
 for(n,opts)in rows{if numbers.contains(n){for(l,w)in "ABCD".chars().zip(opts){out[n][l.to_string()]=serde_json::json!(w);}}}out
}
fn ids(t:&Value)->BTreeSet<String>{crate::intake_text::question_numbers(s(t,"targets")).unwrap_or_default().into_iter().map(|n|n.to_string()).collect()}
fn photos(q:&Value,t:&Value)->BTreeMap<String,i64>{
    let sel=set(&t["images"]);let mut out=BTreeMap::new();if t["type"]!="完形填空"||!matches!(sel.len(),2|3){return out}
    let selected:Vec<_>=list(&q["image_catalog"]).iter().filter(|p|p["image_number"].as_i64().is_some_and(|i|sel.contains(&i))).collect();if selected.len()!=sel.len(){return out}
    for p in selected{let Some(hash)=fingerprint(p)else{return BTreeMap::new()};out.insert(hash,p["image_number"].as_i64().unwrap());}out
}
fn for_paper(q:&Value,t:&Value,paper:&str,items:&str)->Value{
    let want=ids(t);let all=s(t,"targets").contains("全部");let src=&data()[items];if !all&&!want.iter().any(|n|src.get(n).is_some()){return json!({})}
    let expected:BTreeSet<_>=list(&data()[paper]).iter().filter_map(Value::as_str).collect();let actual=photos(q,t);if expected!=actual.keys().map(String::as_str).collect(){return json!({})}
    let mut ret=json!({});for(n,v)in src.as_object().into_iter().flatten(){if all||want.contains(n){ret[n]=v.clone();}}ret
}
pub fn reviewed_items(q:&Value,t:&Value)->Value{for_paper(q,t,"LEONG_PHOTOS","LEONG_ITEMS")}
fn yosemite(q:&Value,t:&Value)->Value{for_paper(q,t,"YOSEMITE_PHOTOS","_YOSEMITE")}
fn reference_page(q:&Value,t:&Value)->Option<i64>{
    if !ids(t).contains("46"){return None}let pages=photos(q,t);let pass=s(data(),"SQUIER_PASSAGE");let options:BTreeSet<_>=list(&data()["SQUIER_OPTIONS"]).iter().filter_map(Value::as_str).collect();
    if !pages.contains_key(pass)||pages.keys().any(|k|k!=pass&&!options.contains(k.as_str())){return None}pages.iter().filter_map(|(k,v)|options.contains(k.as_str()).then_some(*v)).min()
}
pub fn reference_keys(q:&Value,t:&Value)->Value{let Some(img)=reference_page(q,t)else{return json!([])};json!(list(&data()["SQUIER_REFERENCES"]).iter().map(|p|{let l=p[1].as_str().unwrap();json!({"image":img,"key":format!("6.{l}"),"student_key":{"46":l},"passage":data()["SQUIER_SENTENCE"],"candidate_id":format!("zyb-text:{}",p[0].as_str().unwrap())})}).collect::<Vec<_>>())}
pub fn verified_notes(q:&Value,t:&Value)->String{
    let y=yosemite(q,t);if let Some(m)=y.as_object().filter(|m|!m.is_empty()){return format!("【本卷已核的引文与段落】\n{}",m.iter().map(|(n,note)|format!("第{n}空：{}",note.as_str().unwrap_or(""))).collect::<Vec<_>>().join("\n"))}
    let p=reviewed_items(q,t);if let Some(m)=p.as_object().filter(|m|!m.is_empty()){return format!("【本卷原句、选项和卷旁订正】\n{}",m.iter().map(|(n,it)|format!("第{n}空 “{}”。{}",it[2].as_str().unwrap(),it[3].as_str().unwrap())).collect::<Vec<_>>().join("\n"))}
    if reference_page(q,t).is_none(){return String::new()}
    format!("【本卷第46空的批改与资料分歧】{} 第45空的求助对象是车站工作人员。第46空原卷依次为 A. response、B. guidance、C. connection、D. communication。本卷在46旁红笔写 A。核实到的两份同题资料取值不同：截短版本列 A，完整同文版本列 D。讲解时说明 response 指工作人员对求助的回应，communication 指混乱中双方难以沟通，结合句意解释两者的侧重点，明确卷面订正和另一份资料的区别。不能把任一方当作无争议的唯一答案。",data()["SQUIER_SENTENCE"].as_str().unwrap())
}
pub fn conflicts(body:&str,summary:&str,printed:&Value)->BTreeSet<String>{
    let sections=sections(body,&number_keys(printed).into_iter().collect::<HashSet<_>>());let mut wrong=BTreeSet::new();
    for(n,l,word)in segments::summary_items(summary,false,false,false).unwrap_or_default(){let Some(p)=printed.get(&n)else{continue};let correct=p[0].as_str().unwrap();let w=p[1].as_str().unwrap();
        if !l.is_empty()&&l!=correct||!word.is_empty()&&word.to_lowercase()!=w{wrong.insert(n.clone());}
        let parts=sections.get(&n).map(Vec::as_slice).unwrap_or_default();if conclusions(parts,&["PICK","ACCEPTED","INFERRED"]).iter().any(|v|v!=correct){wrong.insert(n.clone());}
        let choices=list(&data()["_OPTIONS"][&n]).iter().filter_map(Value::as_str).collect::<Vec<_>>().join("|");
        let re1=rx(&format!(r"(?i)(?:选(?:择|的是)?|填(?:入|的是)?|答案(?:应[为是]|[为是])|应(?:该)?(?:填|为|用|是))\s*(?:[A-D](?![A-Za-z])\s*[.．、:：（(]?\s*)?({choices})(?![A-Za-z0-9_])"));
        let re2=rx(&format!(r"(?i)(?<![A-Za-z0-9_])({choices})\s*(?:才是(?:正确)?答案|是正确答案|最合适)"));
        if parts.iter().any(|part|[&re1,&re2].iter().any(|re|re.captures_iter(part).flatten().any(|c|{let m=c.get(0).unwrap();c[1].to_lowercase()!=w&&affirmed(part,m.start(),m.end())}))){wrong.insert(n);}
    }wrong
}
fn paragraphs(text:&str)->Vec<(String,Vec<String>)>{let mut out:Vec<(String,Vec<String>)>=vec![];let mut n=String::new();
    for p in rx(r"\n\s*\n|\r?\n").split(text.trim()).flatten(){if let Some(h)=rx(r"^\s*(?:(?:再|接着|最后|先)(?:看|讲|说)\s*)?(?:第\s*)?(\d{1,3})\s*(?:[空题.、，:：]|这里|要|先|再|所在)").captures(p).ok().flatten(){n=h[1].into();}if p.trim().is_empty(){continue}if let Some((_,ps))=out.iter_mut().find(|(k,_)|k==&n){ps.push(p.into())}else{out.push((n.clone(),vec![p.into()]));}}
    out
}
pub fn check_reviewed(ctx:&Review<'_>,model:&mut dyn Models,q:&Value,t:&Value,body:&str,sum:&str,printed:&Value,ours:&Value)->Result<Option<String>>{
    let wrong=conflicts(body,sum,printed);if wrong.is_empty(){return Ok(None)}
    let detail=number_keys(printed).iter().filter(|n|wrong.contains(*n)).map(|n|format!("第{n}题应为 {} {}",printed[n][0].as_str().unwrap(),printed[n][1].as_str().unwrap())).collect::<Vec<_>>().join("、");
    ctx.event("WARN",&format!("答案核对：正文或汇总与原卷完整句、四项及订正冲突，{detail}"))?;
    let mut fixed=json!({});for(n,it)in printed.as_object().unwrap(){if ours.get(n).is_some(){fixed[n]=json!([it[0],format!("{}。{}",it[2].as_str().unwrap(),it[3].as_str().unwrap())]);}}
    let (mut revised,mut closing)=(String::new(),String::new());
    for _ in 0..2{let mut task=t.clone();task["fixed_answers"]=fixed.clone();let Ok(answer)=model.answer(q,&mut task,ctx.index,ctx.total)else{break};let plain=segments::split_unclear(&answer).0;let(b,sm)=segments::split_summary(&plain);revised=b.into();closing=sm.into();
        let parsed=super::keys::summary_answers(&closing,false);if !revised.is_empty()&&number_keys(&fixed).iter().all(|n|parsed.get(n).is_some())&&conflicts(&revised,&closing,printed).is_empty(){break}}
    let mut ordered=vec![];for(n,_,_)in segments::summary_items(sum,false,false,false).unwrap_or_default(){if !ordered.contains(&n){ordered.push(n)}}
    ctx.event("INFO",&format!("已按复核原卷修正对应完形讲解及汇总：{detail}"))?;
    if ordered.is_empty()||ordered.iter().any(|n|printed.get(n).is_none()){return Ok(None)}
    let old:HashMap<_,_>=paragraphs(body).into_iter().collect();let mut fresh:HashMap<_,_>=paragraphs(&revised).into_iter().collect();
    let rejected=conflicts(&revised,&closing,printed);let usable:HashSet<_>=segments::summary_items(&closing,false,false,false).unwrap_or_default().into_iter().map(|(n,_,_)|n).filter(|n|!rejected.contains(n)).collect();
    if usable.len()==1&&fresh.len()==1&&let Some(v)=fresh.remove(""){fresh.insert(usable.iter().next().unwrap().clone(),v);}
    let opts=ordered.iter().flat_map(|n|list(&data()["_OPTIONS"][n]).iter().filter_map(Value::as_str)).collect::<Vec<_>>().join("|");
    let mut texts:Vec<_>=old.get("").into_iter().flatten().filter(|p|!yes(&format!(r"(?i)选\s*[A-D]|(?<![A-Za-z0-9_])(?:{opts})(?![A-Za-z0-9_])"),p)).cloned().collect();
    for n in &ordered{let row=&printed[n];if !wrong.contains(n)&&let Some(v)=old.get(n){texts.extend(v.clone());continue}if usable.contains(n)&&let Some(v)=fresh.get(n)&&
        (conclusions(v,&["PICK","ACCEPTED","INFERRED"]).iter().any(|s|s==row[0].as_str().unwrap())||v.iter().any(|p|answer_words(p,row[1].as_str().unwrap()))){texts.extend(v.clone());continue}
        texts.push(s(&data()["_EXPLANATIONS"],n).into());}
    let closing=ordered.iter().map(|n|format!("{n} {} {}",printed[n][0].as_str().unwrap(),printed[n][1].as_str().unwrap())).collect::<Vec<_>>().join("，");let mut result=texts.join("\n\n");
    if !conflicts(&result,&closing,printed).is_empty(){result=ordered.iter().map(|n|s(&data()["_EXPLANATIONS"],n)).collect::<Vec<_>>().join("\n\n")}
    Ok(Some(format!("{result}\n【汇总】{closing}")))
}
pub fn mixed_review(body:&str,summary:&str,printed:&Value)->Option<(String,String,BTreeSet<String>)>{
    if !crate::config::truthy(printed){return None}let sep=rx(r"[，,；;\n]+\s*(?=(?:第\s*)?\d{1,3}(?!\d))");let mut rows=vec![];let mut previous=0;
    for m in sep.find_iter(summary).flatten(){rows.push(summary[previous..m.start()].to_owned());rows.push(m.as_str().into());previous=m.end()}rows.push(summary[previous..].into());
    let mut numbers=vec![];for r in rows.iter().step_by(2){let vs=segments::summary_items(r,false,false,false).ok()?;let[(n,_,_)]=vs.as_slice()else{return None};if numbers.contains(n){return None}numbers.push(n.clone());}
    if numbers.iter().all(|n|printed.get(n).is_some()){return None}let wrong=conflicts(body,summary,printed);if wrong.is_empty(){return None}
    let orig=paragraphs(body);if numbers.iter().collect::<HashSet<_>>()!=orig.iter().filter(|(n,_)|!n.is_empty()).map(|(n,_)|n).collect(){return None}let mut updated=vec![];
    for(n,parts)in orig{if wrong.contains(&n){updated.push(s(&data()["_EXPLANATIONS"],&n).to_owned());let pos=numbers.iter().position(|r|r==&n)?;rows[pos*2]=format!("{n} {} {}",printed[&n][0].as_str().unwrap(),printed[&n][1].as_str().unwrap());}else{updated.extend(parts)}}
    let b=updated.join("\n\n");let sum=rows.concat();conflicts(&b,&sum,printed).is_empty().then_some((b,sum,wrong))
}
pub fn disclose(q:&Value,t:&Value,body:&str)->(String,String){
    let re=rx(r"\r\n|\r|\n");let mut div=vec![];let mut ps=vec![];let mut last=0;for m in re.find_iter(body).flatten(){ps.push(body[last..m.start()].to_owned());div.push(m.as_str());last=m.end();}ps.push(body[last..].to_owned());
    let(parts,note)=source_disclosure_parts(q,t,&ps);let mut result=String::new();for(i,p)in parts.iter().enumerate(){result.push_str(p);if let Some(delim)=div.get(i){result.push_str(delim)}}(result,note)
}

