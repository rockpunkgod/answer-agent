//! Read the printed numbers and letters independently of the order of a source edition.
use super::*;
use std::collections::{HashMap,HashSet};
const LETTERS:&str="ABCDEFG";
struct Printed<'a>{raw:&'a str,key:String,offsets:Vec<(usize,usize)>}
impl<'a> Printed<'a>{
 fn new(raw:&'a str)->Self{let mut key=String::new();let mut offsets=Vec::new();for(i,c)in raw.char_indices(){let text=match c{'ß'|'ẞ'=>"ss".to_owned(),'ſ'=>"s".into(),_=>c.to_lowercase().collect()};if !text.is_empty()&&text.bytes().all(|b|b.is_ascii_alphanumeric()){for b in text.bytes(){key.push(b as char);offsets.push((i,i+c.len_utf8()))}}}Self{raw,key,offsets}}
 fn before(&self,position:usize,pattern:&str,reach:usize)->Option<String>{let at=self.offsets.get(position).map_or(self.raw.len(),|r|r.0);let prefix=&self.raw[..at];let start=prefix.char_indices().rev().nth(reach.saturating_sub(1)).map_or(0,|r|r.0);rx(&format!(r"{pattern}\s*[\.．、:：)）]?\s*\z")).captures(&prefix[start..]).ok().flatten().map(|m|m[1].to_string())}
 fn locate(&self,probe:&str,start:usize,end:usize)->Option<usize>{let p=Printed::new(probe).key;let wanted=&p.as_bytes()[..p.len().min(80)];if wanted.len()<6{return None}
  // Longest contiguous match, preserving SequenceMatcher's earliest A/B tie break.
  let mut last=vec![0usize;wanted.len()+1];let(mut best,mut a,mut b)=(0,0,0);
  for(i,x)in self.key.as_bytes()[start..end].iter().enumerate(){let mut previous=0;for(j,y)in wanted.iter().enumerate(){let old=last[j+1];last[j+1]=if x==y{previous+1}else{0};previous=old;let size=last[j+1];if size>best{best=size;a=i+1-size;b=j+1-size;}}}
  (best>=6.max(wanted.len().min(40)*6/10)).then(||(start+a).saturating_sub(b))
 }
 fn label(&self,text:&str,start:usize,end:usize,pattern:&str,minimum:usize)->Option<String>{let want=Printed::new(text).key;if want.len()<minimum{return None}let pos=start+self.key[start..end].find(&want)?;if self.key[pos+1..end].contains(&want){return None}let tail=&self.raw[self.offsets[pos+want.len()-1].1..];if yes(r"^(?:[A-Za-z0-9]|[ \t]+[a-z])",tail)&&!yes(r"^(?:[A-G]|\d{1,3})[.．、:：)）]",tail){return None}self.before(pos,pattern,16)}
}
fn field(v:&Value)->String{match v{Value::String(t)=>t.clone(),Value::Number(n)=>n.to_string(),_=>String::new()}}
pub fn align(candidate:&Value,raw:&str)->Value{
 let p=Printed::new(raw);let mut found=vec![];let qs=list(&candidate["questions"]);
 for(i,q)in qs.iter().enumerate(){let words=q["options"].as_object().into_iter().flat_map(|o|o.values()).filter_map(Value::as_str).collect::<Vec<_>>().join(" ");let stem=s(q,"stem");
  if let Some(pos)=p.locate(if stem.is_empty(){&words}else{stem},0,p.key.len()){let n=if stem.is_empty(){None}else{p.before(pos,r"(\d{1,3})",14)};found.push((pos,i,q,n));}}
 if found.is_empty(){return json!({"text":s(candidate,"text"),"reordered":false,"located":0,"anchors":{},"note":"未能在学生照片定位这些题目。以下是资料版本的原文与顺序，题号、选项以学生原卷为准"})}
 found.sort_by_key(|x|x.0);let mut changes=vec![];if found.windows(2).any(|g|g[1].1<g[0].1){changes.push("题目顺序".to_string());}
 let(mut blocks,mut anchors)=(vec![],json!({}));let(mut originals,mut paper)=(HashMap::<String,usize>::new(),HashMap::<String,usize>::new());
 for(slot,(pos,_,q,n))in found.iter().enumerate(){let stop=found.get(slot+1).map_or(p.key.len(),|r|r.0);let printed=p.label(s(q,"stem"),0,p.key.len(),r"(?<!\d)(\d{1,3})",12);let original=field(&q["number"]);let mut labels=json!({});let mut rows=vec![];
  for(k,v)in q["options"].as_object().into_iter().flat_map(|o|o.iter()){let text=v.as_str().unwrap_or("");if let Some(letter)=p.label(text,*pos,stop,r"(?<![A-Za-z])([A-G])",4){labels[k]=json!(letter);}
   let hit=p.locate(text,*pos,(stop+40).min(p.key.len()));let letter=hit.and_then(|i|p.before(i,r"([A-G])",6));rows.push((k,text,hit,letter));}
  if let Some(printed)=printed&& !original.is_empty()&&original.bytes().all(|s|s.is_ascii_digit()){
    *originals.entry(original.clone()).or_default()+=1;*paper.entry(printed.clone()).or_default()+=1;
    let copy=labels.clone();labels.as_object_mut().unwrap().retain(|_,v|copy.as_object().unwrap().values().filter(|other|*other==v).count()==1);
    anchors[&original]=json!({"number":printed,"labels":labels});}
  if rows.iter().all(|r|r.2.is_some()){rows.sort_by_key(|r|r.2);}
  let distinct=rows.iter().filter_map(|r|r.3.as_deref()).collect::<HashSet<_>>();
  let letters:Vec<_>=if distinct.len()==rows.len(){rows.iter().filter_map(|r|r.3.clone()).collect()}else{LETTERS.chars().take(rows.len()).map(|c|c.to_string()).collect()};
  let number=n.clone().unwrap_or_else(||if original.is_empty(){(slot+1).to_string()}else{original.clone()});
  if rows.iter().map(|r|r.0.as_str()).ne(letters.iter().map(String::as_str)){changes.push(format!("第{number}题选项"))}
  if let Some(n)=n&&truthy(&q["number"])&&Value::String(n.clone())!=q["number"]{changes.push(format!("题号 {original}→{n}"))}
  let mut lines=vec![format!("{number}. {}",s(q,"stem")).trim_end().to_string()];let mut mapping=vec![];for(l,r)in letters.iter().zip(rows.iter()){lines.push(format!("{l}. {}",r.1));if l!=r.0{mapping.push(format!("{l}=原{}",r.0));}}
  let detail=format!("学生{number}题=原题{}{}",if original.is_empty(){"?"}else{&original},if mapping.is_empty(){String::new()}else{format!("（{}）",mapping.join("，"))});
  blocks.push((lines.join("\n"),detail));}
 let mut text=std::iter::once(s(candidate,"passage")).chain(blocks.iter().map(|b|b.0.as_str())).filter(|v|!v.is_empty()).collect::<Vec<_>>().join("\n\n");
 let absent:Vec<_>=qs.iter().enumerate().filter(|(i,_)|!found.iter().any(|r|r.1==*i)).map(|(_,q)|format!("原{}. {}",if truthy(&q["number"]){field(&q["number"])}else{"?".into()},s(q,"stem"))).collect();if !absent.is_empty(){text.push_str("\n\n（以下题目在学生这张图片上没有找到，仅作参考）\n");text.push_str(&absent.join("\n"));}
 let changed=!changes.is_empty();let mut seen=HashSet::new();changes.retain(|c|seen.insert(c.clone()));
 let mut note=if changed{format!("原题顺序与学生试卷不同，已按学生试卷调整（{}）：{}",changes.join("、"),blocks.iter().map(|b|b.1.as_str()).collect::<Vec<_>>().join("；"))}else{"原题顺序与学生试卷一致，按学生题号使用".into()};
 anchors.as_object_mut().unwrap().retain(|n,a|originals[n]==1&&paper[s(a,"number")]==1);
 if anchors.as_object().unwrap().len()!=qs.len()||qs.iter().any(|q|anchors[&field(&q["number"])]["labels"].as_object().map_or(0,|a|a.len())!=q["options"].as_object().map_or(0,|m|m.len())){
 note=format!("题号或选项未全部定位。资料顺序供查找，未定位的字母须回学生题面核实。{}",anchors.as_object().unwrap().iter().map(|(n,a)|format!("原{n}题对应学生{}题",s(a,"number"))).collect::<Vec<_>>().join("；"))}
 json!({"text":text,"note":note,"reordered":changed,"located":found.len(),"anchors":anchors})
}

