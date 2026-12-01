use super::*;
use std::collections::HashMap;
fn key(v:&str)->String{rx(r"\W").replace_all(&v.to_lowercase(),"").into_owned()}
fn number(v:&Value)->String{v.as_str().map(str::to_owned).or_else(||v.as_i64().map(|n|n.to_string())).unwrap_or_default()}
fn own_materials(photo:&Value,materials:&[Value],t:&Value,kind:&str)->Vec<Value>{
    let name=s(t,"material").to_lowercase();let name_key=key(&name);let wanted=crate::intake_text::question_numbers(s(t,"targets")).unwrap_or_default().into_iter().map(|n|n.to_string()).collect::<BTreeSet<_>>();
    let whole=matches!(s(t,"targets").trim(),"全部"|"全篇");
    let photographed:Vec<_>=materials.iter().filter(|m|truthy(&m["photographed_rows_only"])).collect();if !photographed.is_empty(){let other=materials.iter().filter(|m|!truthy(&m["photographed_rows_only"])).cloned().collect::<Vec<_>>();let mut out=own_materials(photo,&other,t,kind);
        for m in photographed{if m["type"]==kind&&name.contains(&s(m,"material").to_lowercase()){let rows:Vec<_>=list(&m["items"]).iter().filter(|r|whole||wanted.contains(&number(&r["number"]))).collect();if !rows.is_empty(){let mut v=m.clone();v["items"]=json!(rows);out.push(v);}}}return out
    }
    let siblings:Vec<_>=materials.iter().filter(|m|m["type"]==kind).collect();if siblings.len()<2{return materials.to_vec()}
    let mut counts=HashMap::new();for m in &siblings{for n in list(&m["items"]).iter().map(|i|number(&i["number"])).collect::<HashSet<_>>(){*counts.entry(n).or_insert(0)+=1}}
    let d=fingerprint(photo).unwrap_or_default();let marked=crate::service::question_review::paper_marks(&d);let mut witnesses=marked.iter().filter(|m|m["type"]==kind&&list(&m["aliases"]).iter().filter_map(Value::as_str).any(|a|name.contains(&a.to_lowercase())));let witness=witnesses.next().filter(|_|witnesses.next().is_none());
    let named:Vec<_>=siblings.iter().copied().filter(|m|{let mname=s(m,"material").to_lowercase();let k=key(&mname);(!k.is_empty()&&(k==name_key||k.chars().count().min(name_key.chars().count())>=12&&(name_key.contains(&k)||k.contains(&name_key))))||witness.is_some_and(|w|list(&w["aliases"]).iter().filter_map(Value::as_str).any(|a|mname.contains(&a.to_lowercase())))}).collect();
    if let [home]=named.as_slice(){let mut first=(*home).clone();if let Some(w)=witness{first["verified_wrong"]=json!(list(&w["items"]).iter().map(|i|number(&i["number"])).collect::<Vec<_>>());}let mut out=vec![first];
        let present:BTreeSet<_>=list(&home["items"]).iter().map(|r|number(&r["number"])).collect();let missing:BTreeSet<_>=wanted.difference(&present).cloned().collect();let whole=whole&&wanted.is_empty();
        for m in siblings{if std::ptr::eq(m,*home)||witness.is_some()||missing.is_empty()&&!whole{continue}
            let title=s(m,"material");let page=title.is_empty()||title==kind||yes(r"(?i)试卷|问卷|第\s*\d+\s*页|^page\s*\d+",title);
            let items:Vec<_>=list(&m["items"]).iter().filter(|i|{let n=number(&i["number"]);let title=s(i,"photographed_title");counts.get(&n)==Some(&1)&&(whole||missing.contains(&n))&&(!title.is_empty()&&name.contains(&title.to_lowercase())||page&&missing.contains(&n)||kind=="阅读理解"&&truthy(&i["bottom_pair_verified"])&&super::papers::owner(&name,photo,m,&n))}).collect();
            if !items.is_empty(){let mut v=m.clone();v["items"]=json!(items);out.push(v)}
        }return out
    }
    let candidates:Vec<_>=siblings.iter().copied().filter(|m|list(&m["items"]).iter().any(|r|wanted.contains(&number(&r["number"])))).collect();if wanted.is_empty()||candidates.is_empty(){return materials.to_vec()}
    let unique=candidates.len()==1;let mut result=vec![];for m in candidates{let items:Vec<_>=list(&m["items"]).iter().filter(|i|{let n=number(&i["number"]);wanted.contains(&n)&&(unique||counts.get(&n)==Some(&1))}).collect();if !items.is_empty(){let mut v=m.clone();v["items"]=json!(items);result.push(v);}}result
}
pub fn task_grading(q:&Value,t:&Value)->Value{
    let mut grading=q.get("grading").filter(|v|v.is_object()).cloned().unwrap_or_else(||json!({}));let kind=s(t,"type");let imgs=set(&t["images"]);if imgs.is_empty()||list(&q["image_catalog"]).is_empty()||!crate::planning::is_objective(kind){return grading}
    let photos=list(&q["image_catalog"]).iter().filter(|p|p["image_number"].as_i64().is_some_and(|i|imgs.contains(&i))).collect::<Vec<_>>();
    let lookup=|r:&Value|photos.iter().copied().find(|p|if r["message_id"].is_null(){p["image_number"]==r["image"]}else{p["id"]==r["message_id"]});
    let name=key(s(t,"material"));let checked=!name.is_empty()&&list(&grading["images"]).iter().any(|r|truthy(&r["original_review"])&&lookup(r).is_some()&&list(&r["materials"]).iter().any(|m|m["type"]==kind&&key(s(m,"material"))==name));
    let mut rec=vec![];for r in list(&grading["images"]){let Some(p)=lookup(r) else{continue};let material=list(&r["materials"]);let scoped=if checked&&truthy(&r["original_review"]){material.iter().filter(|m|m["type"]==kind&&key(s(m,"material"))==name).cloned().collect()}else{own_materials(p,material,t,kind)};
        let mut v=r.clone();v["materials"]=json!(scoped);rec.push(v);
    }grading["images"]=json!(rec);grading
}
