use super::*;
use std::collections::BTreeMap;
static SHEETS:LazyLock<Value>=LazyLock::new(||serde_json::from_str(include_str!("../../../../helpdesk/autopilot/grammar_transcripts.json")).unwrap());
const WORD:&str=r"[A-Za-z]+(?:['’-][A-Za-z]+)*";
fn article<'a>(text:&'a str,material:&str)->String{
    // A continuation can share a photo with the start of a different exam, whose
    // blank numbers restart. Keep the first article's text before that heading.
    let starts:Vec<_>=rx(r"(?m)^[ \t]*(?:[（(][一二三四五六七八九十百\d]+[)）][^\n]{0,65}?语法填空|[0-9]{1,2}[.．、][ \t]*(?=[^\n]{0,36}(?:19|20)\d{2})[^\n]{0,75}(?:联考|统考|模拟考试|摸底考试))").find_iter(text).flatten().map(|m|m.start()).collect();
    if starts.is_empty(){return text.into()}let mut pts=vec![0];pts.extend(starts);pts.push(text.len());let chunks:Vec<_>=pts.windows(2).map(|p|&text[p[0]..p[1]]).filter(|s|rx(WORD).find_iter(s).count()>=5).collect();
    if chunks.len()<2{return chunks.concat()}let stop=" with what that which this from their they them were there have into grammar paragraph passage 语法填空 ";let terms=words(r"[a-z]{4,}|[\u4e00-\u9fff]{2,}",&material.to_lowercase());let lower:Vec<_>=chunks.iter().map(|s|s.to_lowercase()).collect();
    let hits:Vec<_>=chunks.iter().enumerate().filter(|(i,_)|terms.iter().any(|t|!stop.contains(&format!(" {t} "))&&lower[*i].contains(t)&&lower.iter().filter(|s|s.contains(t)).count()==1)).collect();if hits.len()==1{hits[0].1.to_string()}else{String::new()}
}
fn before_idx(text:&str,end:usize,len:usize)->usize{text[..end].char_indices().rev().take(len).last().map_or(end,|(i,_)|i)}
fn after_idx(text:&str,start:usize,len:usize)->usize{text[start..].char_indices().nth(len).map_or(text.len(),|(i,_)|i+start)}
fn page_evidence(text:&str,wanted:&BTreeSet<String>)->Vec<(String,Value)>{
    let re=rx(r"(?<![A-Za-z0-9])(\d{1,3})(?![A-Za-z0-9])");let marks:Vec<_>=re.captures_iter(text).flatten().collect();
    let hint=rx(&format!(r"^\s*[._．:：]*\s*[（(]\s*({WORD})\s*[)）]"));let left=rx(&format!(r"({WORD}(?:[ \t\n,]+{WORD}){{0,6}})[ \t_]*$"));let right=rx(&format!(r"^[ \t_]*({WORD}(?:[ \t\n,]+{WORD}){{0,6}})"));
    let explicit:Vec<_>=marks.iter().map(|m|{let m=m.get(0).unwrap();let tail=&text[m.end()..];hint.is_match(tail).unwrap_or(false)||yes(r"_+\s*$",&text[..m.start()])||yes(r"^\s*_+",tail)}).collect();
    let mut out=vec![];for (i,m)in marks.iter().enumerate(){let n=&m[1];if !wanted.contains(n){continue}let span=m.get(0).unwrap();if !explicit[i]{
        let neighbor=[i.checked_sub(1),Some(i+1).filter(|j|*j<marks.len())].into_iter().flatten().any(|j|{let neighbor=marks[j].get(0).unwrap().start();explicit[j]&&marks[j][1].parse::<i64>().unwrap_or(-1000)-n.parse::<i64>().unwrap_or(2000)==j as i64-i as i64&&text[neighbor.min(span.start())..neighbor.max(span.start())].chars().count()<=360});if !neighbor{continue}}
        let leftside=&text[before_idx(text,span.start(),110).max(i.checked_sub(1).map_or(0,|j|marks[j].get(0).unwrap().end()))..span.start()];let rightside=&text[span.end()..after_idx(text,span.end(),110).min(marks.get(i+1).map_or(text.len(),|m|m.get(0).unwrap().start()))];
        let h=hint.captures(rightside).ok().flatten();let rightside=&rightside[h.as_ref().map_or(0,|h|h.get(0).unwrap().end())..];
        if yes(r"(?i)^[.．、)）]\s*(?:What|How|Which|Why|When|Where)\b",rightside){continue}
        // An OCR row can end exactly before the printed blank number on the next row.
        // Python's end anchor also matches immediately before one final newline.
        let prior=left.captures(leftside.strip_suffix('\n').unwrap_or(leftside)).ok().flatten();let Some(next)=right.captures(rightside).ok().flatten() else{continue};
        if prior.is_none()&&!yes(r"[.!?。]\s*_*\s*$",leftside)&&!leftside.trim_matches([' ','_','\t','\r','\n']).is_empty(){continue}
        let before=prior.map(|c|c[1].split_whitespace().collect::<Vec<_>>().join(" ")).unwrap_or_default();let after=next[1].split_whitespace().collect::<Vec<_>>().join(" ");
        if words(WORD,&format!("{before} {after}")).len()<4||before.chars().count()+after.chars().count()<19{continue}
        out.push((n.to_string(),json!({"before":before,"after":after,"hint":h.as_ref().map_or("",|c|&c[1])})));
    }out
}
fn overlaps(a:&Value,b:&Value)->bool{
    for side in ["before","after"]{let mut x=words(WORD,s(a,side));let mut y=words(WORD,s(b,side));if x.is_empty()!=y.is_empty(){return false}if side=="before"{x.reverse();y.reverse();}let len=3.min(x.len()).min(y.len());if x[..len]!=y[..len]{return false}}
    s(a,"hint").is_empty()||s(b,"hint").is_empty()||s(a,"hint").eq_ignore_ascii_case(s(b,"hint"))
}
pub fn grammar_blank_evidence(catalog:&Value,cleaned:&Value,images:&Value,numbers:&BTreeSet<String>,material:&str)->Value{
    let selected=set(images);if selected.is_empty(){return json!({})}let wanted=numbers.iter().filter(|n|!n.is_empty()&&n.chars().all(|c|c.is_ascii_digit())).cloned().collect::<BTreeSet<_>>();
    let mut readings:BTreeMap<String,Vec<Value>>=BTreeMap::new();
    for p in list(catalog){let Some(num)=p["image_number"].as_i64().filter(|n|selected.contains(n)) else{continue};let Some(d)=fingerprint(p) else{continue};let Some(sheet)=list(&SHEETS).iter().find(|s|s["photo"]==d&&s.get("kind").is_none_or(|v|v=="语法填空")) else{continue};
        if (truthy(&sheet["mixed"])||selected.len()>1)&&!list(&sheet["identifiers"]).iter().filter_map(Value::as_str).any(|v|material.to_lowercase().contains(&v.to_lowercase())){continue}
        for(n,v)in sheet["blanks"].as_object().into_iter().flatten(){if wanted.is_empty()||wanted.contains(n){readings.entry(n.into()).or_default().push(json!({"image":num,"photo":d,"before":v[0],"after":v[1],"hint":v[2],"verified":true,"context":s(sheet,"context"),"structure_note":s(&sheet["structure_notes"],n)}));}}
    }
    let mut out=json!({});let mut hits:serde_json::Map<String,Value>=serde_json::Map::new();let mut seen=HashSet::new();
    if !wanted.is_empty(){for (num,text) in list(catalog).iter().map(|p|(p["image_number"].as_i64(),s(p,"text"))).chain(list(cleaned).iter().map(|p|(p["image"].as_i64(),s(p,"text")))){
        let Some(num)=num.filter(|n|selected.contains(n)) else{continue};if text.is_empty()||!seen.insert((num,text)){continue}
        for(n,mut v)in page_evidence(&article(text,material),&wanted){v["image"]=json!(num);v["source"]=json!(seen.len());hits.entry(n).or_insert_with(||json!([])).as_array_mut().unwrap().push(v);}
    }}
    for(n,data)in hits{let rows=list(&data);if rows.iter().enumerate().all(|(i,item)|rows[i+1..].iter().all(|other|overlaps(item,other))){let mut last=rows.last().unwrap().clone();last["corroborated"]=json!(rows.iter().filter_map(|r|r["source"].as_i64()).collect::<BTreeSet<_>>().len()>1);out[n]=last;}}
    for(n,items)in readings{if items.iter().all(|v|["before","after","hint"].iter().all(|k|v[k]==items[0][k])){out[n]=items[0].clone();}}out
}
