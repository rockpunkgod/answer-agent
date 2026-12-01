use super::{journal,keywords,text_key,Regex,LazyLock,WORD,STOP,Value,json,HashSet,Instant,Duration};
use std::{fs,path::Path};
#[path="../../../shared/sequence.rs"] mod sequence;
use sequence::Matcher;
static PHRASE:LazyLock<Regex>=LazyLock::new(||Regex::new(r"[A-Za-z]+(?:['’][A-Za-z]+)?(?:[\s.,!?-]+[A-Za-z]+(?:['’][A-Za-z]+)?)*").unwrap());
static HIDDEN:LazyLock<Regex>=LazyLock::new(||Regex::new(r"(?:参考答案|【答案】|【解析】|〖解题导语〗|答案\s*[:：]|解析\s*[:：]|(?im:^\s*(?:Answer Key|Solutions?|答案|解析|√|✔))|(?i:登录|验证码|请先注册|captcha|sign in to))").unwrap());

pub fn verified_body(raw:&str)->&str{if raw.chars().count()>6500||HIDDEN.is_match(raw){""}else{raw}}
fn distinctive(raw:&str)->usize{
    WORD.find_iter(raw).map(|m|m.as_str().to_ascii_lowercase()).filter(|w|w.len()>=5&&!STOP.contains(w.as_str())).collect::<HashSet<_>>().len()
}
pub fn excerpt(body:&str,raw:&str,second:&str,corroborated:bool)->(String,Vec<(usize,usize)>){
    if raw.is_empty(){return (String::new(),vec![])}
    let mut readings=vec![text_key(raw)];if !second.is_empty(){let r=text_key(second);if r!=readings[0]{readings.push(r)}}
    let words:Vec<_>=WORD.find_iter(body).collect();
    for start in (0..words.len()).step_by(120){
        let candidate=&body[words[start].start()..words[(start+239).min(words.len()-1)].end()];
        let window:Vec<_>=candidate.chars().take(6500).collect();
        let mut chars=Vec::new();let mut offsets=Vec::new();
        for(i,c)in window.iter().enumerate(){
            let lower=c.to_lowercase().collect::<String>();
            if !lower.is_empty() && lower.chars().all(char::is_alphanumeric){chars.extend(lower.chars());offsets.push(i)}
        }
        if chars.len()<32||!(0..=chars.len()-32).step_by(16).any(|i|readings.iter().any(|r|r.contains(&chars[i..i+32].iter().collect::<String>()))){continue}
        let mut spans=Vec::new();let mut strongest=Vec::new();
        for read in &readings{
            let mut runs=Vec::new();
            let matcher=Matcher::from_parts(chars.clone(),read.chars().collect(),false);
            for(a,_,size)in matcher.blocks().into_iter().filter(|b|b.2>=32){
                let Some((&left,&right))=offsets.get(a).zip(offsets.get(a+size-1))else{continue};
                let(mut left,mut right)=(left,right+1);
                while left>0&&left<right&&window[left-1].is_alphabetic()&&window[left].is_alphabetic(){left+=1}
                while right<window.len()&&right>left&&window[right-1].is_alphabetic()&&window[right].is_alphabetic(){right-=1}
                if distinctive(&window[left..right].iter().collect::<String>())<2{continue}
                runs.push((a,a+size));spans.push((left,right));
            }strongest.push(runs)
        }
        let direct=&strongest[0];let independent=strongest.get(1).map_or(&[][..],|x|x.as_slice());
        let mut multi=Vec::new();let mut long=direct.iter().any(|(a,b)|b-a>=150);
        for &(a,b) in direct{for &(c,d) in independent{
            let shared=b.min(d).saturating_sub(a.max(c));
            if d-c>=150 && shared>=48{long=true}
            if shared>=32{multi.push(shared)}
        }}
        if !(long||(corroborated&&multi.len()>=3&&multi.iter().sum::<usize>()>=160)){continue}
        spans.sort_unstable();let mut joined:Vec<(usize,usize)>=Vec::new();
        for(left,right)in spans{
            if let Some(last)=joined.last_mut() && (left<=last.1||window[last.1..left].iter().all(|c|c.is_whitespace())){last.1=last.1.max(right)}else{joined.push((left,right))}
        }
        let excerpt=joined.iter().map(|&(a,b)|window[a..b].iter().collect::<String>().trim().to_owned()).collect::<Vec<_>>().join("\n[…]\n");
        let offset=body[..words[start].start()].chars().count();
        return (excerpt,joined.into_iter().map(|(a,b)|(a+offset,b+offset)).collect())
    }
    (String::new(),vec![])
}
pub fn named_material(material:&str,printed:&str)->bool{
    use crate::brain::paper::material_words;
    let article=format!(" {} ",WORD.find_iter(printed).map(|m|m.as_str().to_ascii_lowercase()).collect::<Vec<_>>().join(" "));
    // The title/rubric exclusion uses the published rubric vocabulary, without the additional phrase stop words.
    let words_for=|v:&str|material_words(v).into_iter().filter(|w|!STOP.contains(w.as_str())||["after","before","could","first","should","their","there","these","those","would","where"].contains(&w.as_str())).collect::<HashSet<_>>();
    for p in PHRASE.find_iter(material){
        let words=WORD.find_iter(p.as_str()).map(|m|m.as_str().to_ascii_lowercase()).collect::<Vec<_>>();
        for span in words.windows(words.len().min(5)){
            let fragment=span.join(" ");
            if article.contains(&format!(" {fragment} "))&&words_for(&fragment).len()>=2{return true}
        }
        if (4..=8).contains(&words.len()){
            for split in 2..words.len()-1{
                let a=words[..split].join(" ");let b=words[split..].join(" ");let left=words_for(&a);let right=words_for(&b);
                if !left.is_empty()&&!right.is_empty()&&left.union(&right).count()>=3&&article.contains(&format!(" {a} "))&&article.contains(&format!(" {b} ")){return true}
            }
        }
    }false
}
fn s(v:&Value)->&str{v.as_str().unwrap_or("")}
fn body_of(source:&Value)->&str{["printed_body","passage","text"].iter().map(|k|s(&source[*k])).find(|x|!x.is_empty()).unwrap_or("")}
pub fn reuse_sources(raw:&str,second:&str,material:&str,sources:&[Value],cache:&Path,deadline:Instant, pdf:&mut impl FnMut(&[u8],&Value,Instant)->Option<Value>)->Option<Value>{
    let mut other=None;
    for source in sources{
        if Instant::now()>=deadline{break}
        let digest=s(&source["pdf_sha"]);
        if digest.len()==64 && digest.bytes().all(|c|matches!(c,b'0'..=b'9'|b'a'..=b'f'))
            && let Ok(data)=fs::read(cache.join(format!("source-{digest}.pdf"))) && journal::sha(&data)==digest
            && let Some(mut hit)=pdf(&data,source,deadline){
                let doc=source["document"].as_str().filter(|s|!s.is_empty()).unwrap_or(s(&source["url"])).split('#').next().unwrap_or("");
                hit["document"]=json!(format!("{doc}#page={}",hit["page"]));hit["status"]=json!("MATCHED");hit["source"]=json!("同单已核原卷");hit["url"]=source["url"].clone();
                hit["pdf_sha"]=json!(digest);hit["reused"]=json!(true);return Some(hit)
        }
        let body=body_of(source);
        if body.is_empty(){continue}
        let (observed,_)=excerpt(body,raw,second,!s(&source["printed_body"]).is_empty()||!s(&source["passage"]).is_empty());
        if observed.is_empty(){continue}
        let mut hit=json!({"status":"MATCHED","source":"同单已核来源","text":observed,"reused":true,"source_only":!named_material(material,body)});
        for key in ["url","document","page","question_id","paper","printed_body"]{if let Some(v)=source.get(key){hit[key]=v.clone()}}
        if hit["source_only"]==false{return Some(hit)}
        other.get_or_insert(hit);
    }other
}
pub trait Sources {
    fn bank(&mut self,raw:&str,digest:&str,keywords:&str)->Result<Vec<Value>,String>;
    fn remember(&mut self,hit:&Value,raw:&str,second:&str,digest:&str,previously_verified:bool)->Result<(),String>;
    fn pdf_match(&mut self,bytes:&[u8],source:&Value,raw:&str,second:&str,material:&str,deadline:Instant)->Option<Value>;
    #[allow(clippy::too_many_arguments)]
    fn public(&mut self,title:&str,phrase:&str,school:&str,tags:&[String],raw:&str,second:&str,material:&str,urls:&[String],deadline:Instant)->Result<Option<Value>,String>;
}
#[allow(clippy::too_many_arguments)]
pub fn lookup(service:&mut impl Sources,home:&Path,mode:&str,raw:&str,second:&str,digest:&str,material:&str,urls:&[String],limit:Instant,sources:&[Value],local_only:bool)->Value{
    let deadline=limit.min(Instant::now()+Duration::from_secs(22));let expired=||json!({"status":"BUDGET_EXPIRED"});
    if Instant::now()>=deadline{return expired()}
    let cache=home.join("keyword-search");
    let mut reused=reuse_sources(raw,second,material,sources,&cache,deadline,&mut |d,s,t|service.pdf_match(d,s,raw,second,material,t));
    let save_verified=|svc:&mut dyn Sources,hit:&mut Value,was_verified|{
        if !s(&hit["printed_body"]).is_empty() && mode!="off" && let Err(err)=svc.remember(hit,raw,second,digest,was_verified){hit["bank_error"]=json!(err)}
    };
    if let Some(hit)=reused.as_mut().filter(|v|v["source_only"]!=true){save_verified(service,hit,true);return hit.clone()}
    let(school,tags,title,phrase)=keywords(raw,second);
    if matches!(mode,"on"|"supplement"){
        for mut candidate in service.bank(raw,digest,if phrase.is_empty(){raw}else{&phrase}).unwrap_or_default(){
            candidate["paper"]=candidate["hint_id"].clone();
            let Some(mut hit)=reuse_sources(raw,second,material,&[candidate],&cache,deadline,&mut |d,s,t|service.pdf_match(d,s,raw,second,material,t))else{continue};
            if hit["source_only"]!=true{hit["source"]=json!("本地原卷库");return hit}reused.get_or_insert(hit);
        }
    }
    if title.is_empty()&&phrase.is_empty()&&urls.is_empty(){return reused.unwrap_or_else(||json!({"status":if local_only{"UNCONFIRMED"}else{"NO_KEYWORDS"}}))}
    if fs::create_dir_all(&cache).is_err(){return json!({"status":"UNAVAILABLE","error":"OSError"})}
    let name=journal::sha(format!("v2:{digest}:{title}:{phrase}:{}:{}",text_key(raw),text_key(second)));
    let read=|p:&Path|fs::read(p).ok().and_then(|v|serde_json::from_slice::<Value>(&v).ok()).filter(Value::is_object).unwrap_or_else(||json!({}));
    let mut prior=read(&cache.join(format!("{name}.json")));
    if prior["status"]=="MATCHED"{
        prior["reused"]=json!(true);
        if !material.is_empty()&&!named_material(material,body_of(&prior)){prior["source_only"]=json!(true);reused.get_or_insert(prior);}
        else if prior["source_only"]!=true{return prior}else{reused.get_or_insert(prior);}
    }
    let file=cache.join(format!("{}.json",journal::sha(format!("v3:{name}:{material}"))));
    let _guard=match journal::hold(&file.with_extension("lock"),Duration::from_millis(250)){Ok(f)=>f,Err(e)=>return if e=="Resource busy; bounded wait expired"{json!({"status":"IN_PROGRESS"})}else{json!({"status":"UNAVAILABLE","error":"OSError"})}};
    let mut old=read(&file);
    if old["status"]=="MATCHED"&&old["source"]=="公开原卷"&&!material.is_empty()&&old["material_verified"]!=true&&!named_material(material,body_of(&old)){old["source_only"]=json!(true)}
    let matched=old["status"]=="MATCHED";let primary=matched&&old["source_only"]!=true;
    if local_only{
        if primary{old["reused"]=json!(true);return old}
        return reused.unwrap_or_else(||if matched{old["reused"]=json!(true);old}else{json!({"status":"UNCONFIRMED"})})
    }
    let inputs=std::iter::once("catalog-v1".to_owned()).chain(urls.iter().cloned()).collect::<Vec<_>>();
    let ttl=if old["status"]=="UNAVAILABLE"{300.}else{3600.};
    if primary||(old["web_inputs"]==json!(inputs)&&super::wall_now()-old["at"].as_f64().unwrap_or(0.)<ttl){old["reused"]=json!(true);return old}
    if Instant::now()>=deadline{return expired()}
    let mut result=match service.public(&title,&phrase,&school,&tags,raw,second,material,urls,deadline){
        Ok(public)=>{
            let mut out=public.unwrap_or_else(||json!({}));
            if out.as_object().is_none_or(|v|v.is_empty()){
                if Instant::now()>=deadline{return expired()}
                if matched{out=old}
            }
            out["status"]=json!(if s(&out["text"]).is_empty(){"UNCONFIRMED"}else{"MATCHED"});out
        }
        Err(error)=>if matched{old}else{json!({"status":"UNAVAILABLE","error":error})}
    };
    if result["status"]!="MATCHED"&&let Some(hit)=reused{result=hit}
    if result["status"]=="MATCHED"{save_verified(service,&mut result,false)}
    if result.get("query").is_none(){result["query"]=json!(if title.is_empty(){&phrase}else{&title})}
    result["web_inputs"]=json!(inputs);result["at"]=json!(super::wall_now());
    if journal::save(&file,&result).is_err(){result["cache_error"]=json!("OSError")}
    result
}
