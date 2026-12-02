use super::*;
use crate::answer_flow::keys::parse_key;
use std::collections::HashMap;
pub fn whole_material_name(t:&Value)->&str{if yes(r"^(?:全部(?:可见题)?|全篇|整篇)(?:[（(][^）)]*[）)])?\z",s(t,"targets").trim()){s(t,"material")}else{""}}
fn digests(photos:&[&Value])->BTreeSet<String>{photos.iter().map(|p|fingerprint(p).unwrap_or_default()).collect()}
fn strings(v:&Value)->BTreeSet<String>{list(v).iter().filter_map(Value::as_str).map(str::to_owned).collect()}
pub fn checked_print_rows(photos:&[&Value],kind:&str,wanted:&BTreeSet<String>,whole:&str)->Value{
    if wanted.is_empty()&&whole.is_empty(){return json!({})}let pages=digests(photos);let mut found=json!({});
    for sheet in list(&VERIFIED["printed_question_rows"]){if sheet["type"]!=kind{continue}let required=strings(&sheet["photos"]);let alt=strings(&sheet["equivalent_photos"]);let mut all=required.clone();all.extend(alt.iter().cloned());
        if !alt.is_empty(){if required.len()!=1||pages.is_disjoint(&all){continue}all.extend(strings(&sheet["companion_photos"]));if !pages.is_subset(&all){continue}}else if !pages.is_superset(&required){continue}
        let title=s(sheet,"whole_material");let full=wanted.is_empty()&&!title.is_empty()&&(!alt.is_empty()||pages==required)&&yes(&format!(r"(?i)(?<!\w){}(?!\w)",regex::escape(title)),whole);
        for(n,row)in sheet["rows"].as_object().into_iter().flatten(){if full||wanted.contains(n){match found.get(n){None=>found[n]=row.clone(),Some(old) if old!=row=>found[n]=Value::Null,_=>()}}}
    }
    let mut out=json!({});for n in number_keys(&found){if truthy(&found[&n]){out[&n]=found[&n].clone()}}out
}
pub(super) fn owner(title:&str,photo:&Value,material:&Value,n:&str)->bool{
    let phrase=|s:&str|format!(" {} ",words(r"\w+",&s.to_lowercase()).join(" "));let needle=phrase(title);
    if needle.trim().is_empty(){return false}if phrase(s(material,"material")).contains(&needle){return true}
    let sep=rx(r"(?m)^\s*(?:[A-D]|Passage\s+[A-Z0-9]+)\s*$");let pattern=rx(&format!(r"(?im)^\s*(?:[A-D]\s*[.．]?\s*)?{}\s*[.．、]\s*(?:what|how|why|which|who|where|when|according)\b",regex::escape(n)));
    let parts:Vec<_>=sep.split(s(photo,"text")).flatten().filter_map(|p|pattern.find(p).ok().flatten().map(|m|&p[..m.start()])).collect();parts.len()==1&&phrase(parts[0]).contains(&needle)
}
fn reference_letters(search:&Value,photos:&[&Value],printed:&Value)->BTreeSet<String>{
    let pages=digests(photos);let mut out=BTreeSet::new();let norm=|text:&str|words("[a-z0-9]+",&text.to_lowercase());
    for rec in list(&search["images"]){if !pages.contains(s(rec,"image_sha256")){continue}for m in list(&rec["matches"]){
        let Some(c)=list(&rec["candidates"]).iter().rev().find(|c|c["hint_id"]==m["candidate_id"]) else{continue};
        let mut hits=list(&c["questions"]).iter().filter(|r|r["options"].is_object()&&norm(s(r,"stem"))==norm(s(printed,"stem"))&&printed["options"].as_object().into_iter().flatten().all(|(k,v)|norm(s(&r["options"],k))==norm(v.as_str().unwrap_or(""))));
        if let Some(row)=hits.next()&&hits.next().is_none(){let key=parse_key(s(m,"answer_key"));let n=row["number"].as_i64().map(|i|i.to_string()).or_else(||row["number"].as_str().map(str::to_owned)).unwrap_or_default();if matches!(s(&key,&n),"A"|"B"|"C"|"D"){out.insert(s(&key,&n).into());}}
    }}out
}
pub fn reviewed_ink_for(photos:&[&Value],kind:&str,numbers:&BTreeSet<String>,whole:&str,grading:&Value,search:&Value)->String{
    let mut notes=vec![];let mut checked_marks=HashSet::new();for photo in photos{let d=fingerprint(photo).unwrap_or_default();let section=&VERIFIED["ink_reviews"][d][kind];let mut selected=numbers.clone();
        if selected.is_empty()&&!whole.is_empty()&&truthy(section){for n in number_keys(&section["items"]){let title=section["owners"].get(&n).unwrap_or(&section["title"]).as_str().unwrap_or("");let label=s(section,"passage_label");
            if !title.is_empty()&&yes(&format!(r"(?i)(?<![A-Za-z0-9]){}(?![A-Za-z0-9])",regex::escape(title)),whole)||!label.is_empty()&&yes(&format!(r"(?i)(?<![A-Za-z]){}\s*篇",regex::escape(label)),whole){selected.insert(n);}
        }}
        let mut nums:Vec<_>=selected.iter().collect();nums.sort_by_key(|n|n.parse::<u32>().unwrap_or(u32::MAX));for n in nums{let row=&section["items"][n];if !truthy(row){continue}let mut facts=vec![];let orig=s(row,"student");
            if truthy(&row["handwritten_suffix"]){facts.push(format!("黑笔在括号词旁补写 {}，合起来是 {orig}",s(row,"handwritten_suffix")))}else if row.get("student").is_some(){facts.push(format!("{}{}",if kind=="语法填空"{"黑笔原填 "}else{"黑笔原选 "},if orig=="?"{"看不清"}else{orig}))}
            if row.get("mark").is_some(){facts.push(format!("批改 {}",s(row,"mark")))}
            if kind=="阅读理解" && matches!(orig,"A"|"B"|"C"|"D") && !truthy(&row["correction_unclear"])
                && (row["mark"]=="对" && row["correction"]=="" || row["mark"]=="错" && matches!(s(row,"correction"),"A"|"B"|"C"|"D"))
                && let Some(id)=photo["id"].as_i64(){checked_marks.insert((id,n.clone()));}
            if truthy(&row["correction_unclear"]){facts.push("红笔订正未能辨清".into())}else if truthy(&row["correction"]){facts.push(format!("红笔订正 {}",s(row,"correction")))}
            notes.push(format!("图{}{kind}第{n}题：{}。",photo["image_number"],facts.join("，")));let red=s(row,"correction");
            if kind=="阅读理解"&&truthy(search)&&matches!(red,"A"|"B"|"C"|"D"){let checked=checked_print_rows(photos,kind,&BTreeSet::from([n.clone()]),"");if let Some(row)=checked.get(n){let refs=reference_letters(search,photos,row);if refs.iter().any(|a|a!=red){notes.push(format!("第{n}题卷面红笔为 {red}；搜题同题干、同序选项的参考答案为 {}。两处有分歧，结合题干所问和指定段落辨析。",refs.into_iter().collect::<Vec<_>>().join("、")));}}}
            if truthy(&row["confirmed_answer"]){notes.push(format!("第{n}题已确认的本卷答案为 {}. {} 同篇原文依据：“{}”。",s(row,"confirmed_answer"),s(row,"option_text"),s(row,"printed_evidence")));}
        }
    }
    if kind=="阅读理解"&&truthy(grading){let mut located:Vec<(String,Vec<(&Value,&Value,&Value)>)>=vec![];let by_id:HashMap<_,_>=photos.iter().filter_map(|p|Some((p["id"].as_i64()?,*p))).collect();
        for r in list(&grading["images"]){let Some(p)=r["message_id"].as_i64().and_then(|n|by_id.get(&n)).copied() else{continue};if r["status"]!="GRADED"{continue}for m in list(&r["materials"]){for row in list(&m["items"]){let n=row["number"].as_i64().filter(|n|*n>0).map(|n|n.to_string()).or_else(||row["number"].as_str().filter(|s|!s.is_empty()&&s.chars().all(|c|c.is_ascii_digit())).map(str::to_owned));if let Some(n)=n{if let Some((_,obs))=located.iter_mut().find(|(key,_)|key==&n){obs.push((p,m,row));}else{located.push((n,vec![(p,m,row)]))}}}}}
        for(n,obs)in located{
            let reviewed = |p:&Value|p["id"].as_i64().is_some_and(|id|checked_marks.contains(&(id,n.clone())));
            for(p,_,row)in &obs{if reviewed(p){continue}let t=s(row,"photographed_title");let red=s(row,"correction");if !t.is_empty()&&matches!(red,"A"|"B"|"C"|"D")&&(numbers.contains(&n)||!whole.is_empty()&&whole.to_lowercase().contains(&t.to_lowercase())){notes.push(format!("图{}{kind}第{n}题：卷面另写红 {red}，黑笔原选待核。",p["image_number"]));}}
            let [(p,m,row)]=obs.as_slice() else{continue};if reviewed(p){continue}let mark=s(row,"margin_letter");if numbers.contains(&n)&&m["type"]==kind&&matches!(mark,"A"|"B"|"C"|"D"){notes.push(format!("图{}{kind}第{n}题：题旁红字 {mark}，本图未见黑笔原选。",p["image_number"]));continue}
            if !numbers.contains(&n)&&(!truthy(&row["bottom_pair_verified"])||!owner(whole,p,m,&n)){continue}
            if !(m["type"]=="其他"||m["type"]==kind)||!(truthy(&row["paired_mark_verified"])||truthy(&row["margin_letter_verified"])){continue}
            let d=fingerprint(p).unwrap_or_default();if VERIFIED["ink_reviews"][d][kind]["items"].get(&n).is_some(){continue}
            let red=s(row,"correction");if row["mark"]!="错"||!matches!(red,"A"|"B"|"C"|"D")||truthy(&row["correction_unclear"]){continue}
            let black=if truthy(&row["margin_original_verified"])&&!truthy(&row["original_uncertain"])&&matches!(s(row,"student"),"A"|"B"|"C"|"D"){format!("原选 {}，",s(row,"student"))}else{String::new()};
            notes.push(format!("图{}{kind}第{n}题：{black}卷面订正 {red}。",p["image_number"]));
        }
    }notes.join("\n")
}
pub fn reviewed_ink_notes(q:&Value,t:&Value)->String{let wanted=crate::intake_text::question_numbers(s(t,"targets").split(['（','(']).next().unwrap_or("")).unwrap_or_default().into_iter().map(|n|n.to_string()).collect();let imgs=set(&t["images"]);let photos=list(&q["image_catalog"]).iter().filter(|p|p["image_number"].as_i64().is_some_and(|i|imgs.contains(&i))).collect::<Vec<_>>();
    reviewed_ink_for(&photos,s(t,"type"),&wanted,whole_material_name(t),&q["grading"],&q["search_result"])}

