//! Check the genre requested by the printed assignment and any greeting supplied on the draft.
use super::{ADDRESSEE,content,salutation_conflict};
use crate::checked_papers::{rows,text,truthy};
use regex::Regex;
use serde_json::Value;
use std::{collections::BTreeSet,sync::LazyLock};
static STATED:LazyLock<Regex>=LazyLock::new(||Regex::new(r"(?:题目|题面|本题|这次任务|任务)[^。；\n]{0,10}?(?:要的是|要求|明确是|让你|要你|写的是|是)([^。；，,\n]{0,40})|按([^。；，,\n]{0,12}?)(?:的)?(?:要求|格式)").unwrap());
static SUPPLIED:LazyLock<Regex>=LazyLock::new(||Regex::new(r"开头[^\n。]{0,18}(?:给出|写好)").unwrap());
pub fn stated(body:&str)->BTreeSet<&'static str>{
    let mut out=BTreeSet::new();for c in STATED.captures_iter(body){
        let text=c.get(1).filter(|m|!m.is_empty()).or_else(||c.get(2)).map_or("",|m|m.as_str());
        out.extend(content::GENRES.iter().filter(|(_,r)|r.is_match(text)).map(|(name,_)|*name));
    }out
}
pub fn greeting(q:&Value,t:&Value,body:&str)->String{
    let u=&t["unit"];if u["kind"]!="应用文"||!truthy(&u["draft"]){return String::new()}
    let pictures=rows(&q["image_catalog"]).iter().filter(|p|p["image_number"]==u["draft"][0][0]).cloned().collect::<Vec<_>>();
    if pictures.first().is_none_or(|p|!SUPPLIED.is_match(content::writing_section(text(&p["text"])))){return String::new()}
    let openings=body.lines().map(|l|l.trim_matches([' ','\t',',','，','.','。',':','：','!','！'])).filter(|l|ADDRESSEE.find(l).is_some_and(|m|m.start()==0&&m.end()==l.len())).collect::<BTreeSet<_>>();
    if openings.len()!=1{return String::new()}
    let mut edited=u.clone();edited["first"]=(*openings.first().unwrap()).into();
    let mut units=vec![edited];units.extend(rows(&q["context_plan"]["writing_units"]).iter().filter(|s|s["unit"]!=u["unit"]||s["origin"]!=u["origin"]).cloned());
    salutation_conflict(&units,&pictures)
}
