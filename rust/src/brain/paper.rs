//! Read only the selected article, keeping question numbers with the printed column.
use super::{items,s};
use crate::{answer_flow::evidence,config::truthy,materials::fingerprint};
use answer_vision::{detector::PageOcr,reading_passages as layout};
use regex::Regex;
use serde_json::{Value,json};
use std::{collections::BTreeSet,path::Path,sync::LazyLock};

static TERMS:LazyLock<Regex>=LazyLock::new(||Regex::new(r"[A-Za-z]{4,}|\b(?:19|20)\d{2}\b").unwrap());
static NAMES:LazyLock<Regex>=LazyLock::new(||Regex::new(r"\b[A-Z][a-z]{3,}\b").unwrap());
static ENG:LazyLock<Regex>=LazyLock::new(||Regex::new(r"[A-Za-z]{2,}").unwrap());
static NUMBERS:LazyLock<Regex>=LazyLock::new(||Regex::new(r"\d+").unwrap());
pub fn material_words(text:&str)->BTreeSet<String>{
    TERMS.find_iter(text).map(|v|v.as_str().to_ascii_lowercase()).filter(|w|!matches!(w.as_str(),
    "paragraph"|"question"|"reading"|"passage"|"text"|"article"|"what"|"with"|"about"|"from"|"when"|
    "which"|"that"|"this"|"they"|"their"|"does"|"have"|"underlined"|"words"|"following"|"according")).collect()
}
pub fn reading_passages(ocr:&mut PageOcr,q:&Value,t:&Value)->Vec<Value>{
    if !matches!(s(&t["type"]),"阅读理解"|"客观题方法"){return vec![]}
    let numbers:BTreeSet<_>=items(&t["images"]).iter().filter_map(Value::as_i64).collect();
    let title=s(&t["material"]);let material=material_words(title);
    if numbers.is_empty()||material.is_empty(){return vec![]}
    let names=NAMES.find_iter(title).map(|m|Regex::new(&format!(r"\b{}\b",m.as_str())).unwrap()).collect::<Vec<_>>();
    let target=s(&t["targets"]);let mut wanted:BTreeSet<_>=evidence::missing_targets(target,"").into_iter().collect();
    if wanted.is_empty(){wanted.extend(NUMBERS.find_iter(target).map(|m|m.as_str().to_owned()));}
    let photos=items(&q["image_catalog"]).iter().filter(|p|p["image_number"].as_i64().is_some_and(|n|numbers.contains(&n))).collect::<Vec<_>>();
    let matched=|p:&str,qs:&Value|{
        let words=material_words(&format!("{p} {}",qs.as_object().into_iter().flatten().map(|(_,v)|s(v)).collect::<Vec<_>>().join(" ")));
        material.intersection(&words).take(2).count()>=2.min(material.len())
    };
    if photos.len()==numbers.len()&&let Some(sheet)=evidence::reading_transcript(&photos,&wanted,false){
        let passage=items(&sheet["paragraphs"]).iter().map(s).collect::<Vec<_>>().join("\n");
        let mut stems=json!({});for(n,v)in sheet["questions"].as_object().into_iter().flatten(){stems[n]=v["stem"].clone();}
        if (wanted.is_empty()||wanted.iter().any(|n|stems.get(n).is_some()))&&matched(&passage,&stems){
            return vec![json!({"image_number":numbers.first(),"source_images":numbers,"text":passage,"questions":stems,"verified_paragraphs":true})]
        }
    }
    let mut results:Vec<Value>=vec![];
    for p in photos{
        let number=p["image_number"].as_i64().unwrap();
        let Some(path)=p["image_path"].as_str().filter(|s|!s.is_empty()) else{continue};
        let Ok(cols)=layout::photo(ocr,Path::new(path))else{continue};
        for(index,(pars,stems))in layout::blocks(&cols).into_iter().enumerate(){
            let passage=pars.join("\n");if ENG.find_iter(&passage).take(25).count()<25{continue}
            let mut scoped=json!({});for(n,v)in stems.as_object().into_iter().flatten(){if wanted.is_empty()||wanted.contains(n){scoped[n]=v.clone();}}
            if truthy(&stems)&&!truthy(&scoped){continue}
            let previous=results.last().filter(|b|truthy(&scoped)&&!truthy(&b["questions"])&&b["image_number"]==number-1);
            let continued=index==0&&previous.is_some_and(|last|names.iter().any(|n|n.is_match(&passage)&&n.is_match(s(&last["text"]))));
            if !matched(&passage,&scoped)&&!continued{continue}
            let mut block=json!({"image_number":number,"text":passage,"questions":scoped});
            if let Some(last)=previous{
                let prior=material_words(s(&last["text"]));let words=material_words(&passage);
                if material.iter().any(|w|prior.contains(w)&&words.contains(w)){
                    block["text"]=format!("{}\n{passage}",s(&last["text"])).into();
                    block["source_images"]=json!([number-1,number]);results.pop();
                }
            }
            results.push(block)
        }
    }
    if !wanted.is_empty()&&results.iter().any(|r|truthy(&r["questions"])){results.retain(|r|truthy(&r["questions"]));}
    results
}
pub fn reading_context(ocr:&mut PageOcr,q:&Value,t:&Value)->String{
    let blocks=reading_passages(ocr,q,t);if blocks.is_empty(){return String::new()}
    let mut sections=vec!["原卷阅读正文（按本题图片的印刷栏顺序，段首/页首可能残缺）。题干限定段落、人物、时间或研究范围时，先在原卷定位，再核对选项。直接引语连同署名一起读，保留比较、转折、先后、否定及可能性。段号只有在原图篇首和段界均清楚时才写；只看到片段时用原句定位。".to_owned()];
    for b in blocks{
        let nums=b["questions"].as_object().into_iter().flatten().map(|(n,_)|n.as_str()).collect::<Vec<_>>().join("、");
        let source=if truthy(&b["source_images"]){items(&b["source_images"]).iter().map(Value::to_string).collect::<Vec<_>>().join("、")}else{b["image_number"].to_string()};
        let title=if nums.is_empty(){"（正文片段）".into()}else{format!("（可见印刷题号 {nums}）")};
        let text=s(&b["text"]);let passage=if truthy(&b["verified_paragraphs"]){text.lines().enumerate().map(|(i,l)|format!("第{}段 {l}",i+1)).collect::<Vec<_>>().join("\n")}else{text.to_owned()};
        sections.push(format!("图{source}{title}\n{passage}"));
    }sections.join("\n\n")
}
pub fn checked_source(q:&Value,t:&Value)->String{
    let name=s(&t["checked_section"]);let data=&*evidence::VERIFIED;let section=&data["sections"][name];
    if !truthy(section)||t["type"]!=section["type"]{return String::new()}
    let pages=super::turns::selected(q,t);
    if items(&t["images"]).iter().any(|n|!pages.iter().any(|p|p["image_number"]==*n)){return String::new()}
    let Some(observed)=pages.iter().map(|p|fingerprint(p)).collect::<Option<BTreeSet<_>>>() else{return String::new()};
    let required=items(&section["pages"]).iter().map(|v|s(v).to_owned()).collect();
    if observed!=required{return String::new()}
    let wanted=crate::intake_text::question_numbers(s(&t["targets"])).unwrap_or_default();
    if wanted.is_empty()||wanted.iter().any(|n|section["items"].get(n.to_string()).is_none()){return String::new()}
    let mut lines=vec![format!("【本篇印刷原文、题干和本卷选项：{}】",s(&t["material"]))];
    lines.extend(items(&data["printed"][name]).iter().enumerate().map(|(i,p)|format!("第{}段 {}",i+1,s(p))));
    if t["type"]=="七选五"{for(k,v)in data["gap_bank"].as_object().into_iter().flatten(){lines.push(format!("{k}. {}",s(v)))}}
    for(n,v)in section["items"].as_object().into_iter().flatten(){if n.parse().is_ok_and(|x|wanted.contains(&x)){
        lines.push(format!("第{n}题：{}",s(&v["stem"])));
        for (c,option)in ('A'..='D').zip(items(&v["options"])){lines.push(format!("{c}. {}",s(option)))}
    }}lines.join("\n")
}
