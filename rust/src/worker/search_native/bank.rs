//! The local FTS paper bank and answer standing, shared with prior AnswerAutopilot versions.
use super::{allowed,journal::sha,lookup,matching,wall_now};
use answer_vision::writing::spaced_json;
use rusqlite::{Connection,OptionalExtension,params};
use serde_json::{json,Value};
use std::{collections::{BTreeSet,HashMap,HashSet},fmt::Write,fs,path::Path,time::Duration,sync::LazyLock};
use regex::Regex;
type Result<T>=std::result::Result<T,Box<dyn std::error::Error>>;
const LEVELS:[&str;5]=["verified","original_key","red_pen","student","model"];
const SCHEMA:&str="CREATE TABLE IF NOT EXISTS papers(id INTEGER PRIMARY KEY AUTOINCREMENT,key TEXT UNIQUE NOT NULL,kind TEXT,title TEXT,candidate TEXT NOT NULL,analysis TEXT,source TEXT NOT NULL,created_at REAL,updated_at REAL);
CREATE TABLE IF NOT EXISTS items(paper_id INTEGER NOT NULL,number TEXT NOT NULL,level TEXT NOT NULL,answer TEXT NOT NULL,explanation TEXT,source TEXT,updated_at REAL,PRIMARY KEY(paper_id,number,level));
CREATE TABLE IF NOT EXISTS photos(sha256 TEXT NOT NULL,paper_id INTEGER NOT NULL,how TEXT,at REAL,PRIMARY KEY(sha256,paper_id));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(body);";
static WORD:LazyLock<Regex>=LazyLock::new(||Regex::new("[A-Za-z]{6,}").unwrap());
const STOP:[&str;19]=["which","what","their","there","these","those","would","could","should","about","after","before","other","people","because","following","according","passage","paragraph"];
fn s(v:&Value)->&str{v.as_str().unwrap_or("")}
pub fn open(home:&Path,verified:&Path)->Result<Connection>{
    let mut db=Connection::open(home.join("paper-bank.db"))?;db.busy_timeout(Duration::from_secs(10))?;
    db.pragma_update(None,"journal_mode","WAL")?;db.execute_batch(SCHEMA)?;
    let raw=fs::read(verified)?;let digest=sha(&raw);
    let cached=db.query_row("SELECT value FROM meta WHERE key='seed'",[],|r|r.get::<_,String>(0)).optional()?;
    if cached.as_deref()!=Some(&digest){
        let tx=db.transaction()?;let data:Value=serde_json::from_slice(&raw)?;
        for(name,section)in data["sections"].as_object().ok_or("missing verified sections")?{
            let passage=data["printed"][name].as_array().into_iter().flatten().filter_map(Value::as_str).collect::<Vec<_>>().join("\n");
            let kind=s(&section["type"]);let mut rows=vec![name.clone(),passage.clone()];let mut questions=Vec::new();
            let items=section["items"].as_object().ok_or("missing verified questions")?;
            for(n,row)in items{
                let opts=row["options"].as_array().map(Vec::as_slice).unwrap_or(&[]);
                let mut options=if opts.is_empty()&&kind=="七选五"{data["gap_bank"].clone()}else{json!({})};
                let stem=s(&row["stem"]);rows.push(format!("{n}. {stem}"));
                for(i,v)in opts.iter().enumerate(){let k=char::from_u32(65+i as u32).ok_or("invalid option")?.to_string();options[&k]=v.clone();rows.push(format!("{k}. {}",s(v)))}
                questions.push(json!({"number":n,"stem":stem,"options":options}));
            }
            if kind=="七选五"{for(k,v)in data["gap_bank"].as_object().into_iter().flatten(){rows.push(format!("{k}. {}",s(v)))}}
            let body=rows.join("\n").trim().to_owned();let mut candidate=json!({"text":body,"passage":passage,"questions":questions,"text_sha256":sha(&body)});
            let pages=section["pages"].as_array().map(Vec::as_slice).unwrap_or(&[]);
            if !passage.is_empty() && let Some(full)=section["full_print_pages"].as_array().filter(|a|!a.is_empty()){
                let fs:BTreeSet<_>=full.iter().filter(|p|pages.contains(p)).filter_map(Value::as_str).collect();candidate["full_print_pages"]=json!(fs);
            }
            let id=upsert(&tx,&format!("verified:{name}"),&candidate,kind,name,"","verified_papers.json")?;
            for(n,row)in items{put_item(&tx,id,n,s(&row["answer"]),s(&row["explanation"]),"verified","verified_papers.json")?}
            for p in pages{tx.execute("INSERT OR IGNORE INTO photos(sha256,paper_id,how,at) VALUES(?,?,?,?)",params![s(p),id,"verified_papers.json",wall_now()])?;}
        }
        tx.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('seed',?)",[digest])?;tx.commit()?;
    }
    Ok(db)
}
fn upsert(db:&Connection,key:&str,c:&Value,kind:&str,title:&str,analysis:&str,source:&str)->Result<i64>{
    let exists=db.query_row("SELECT id FROM papers WHERE key=?",[key],|r|r.get(0)).optional()?;
    let now=wall_now();let text=spaced_json(c);
    let id=if let Some(id)=exists{
        db.execute("UPDATE papers SET candidate=?,analysis=?,kind=?,title=?,updated_at=? WHERE id=?",params![text,analysis,kind,title,now,id])?;
        db.execute("DELETE FROM papers_fts WHERE rowid=?",[id])?;id
    }else{db.execute("INSERT INTO papers(key,kind,title,candidate,analysis,source,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",params![key,kind,title,text,analysis,source,now,now])?;db.last_insert_rowid()};
    db.execute("INSERT INTO papers_fts(rowid,body) VALUES(?,?)",params![id,s(&c["text"])])?;Ok(id)
}
fn put_item(db:&Connection,id:i64,n:&str,answer:&str,explanation:&str,level:&str,source:&str)->Result<()>{
    db.execute("INSERT OR REPLACE INTO items(paper_id,number,level,answer,explanation,source,updated_at) VALUES(?,?,?,?,?,?,?)",params![id,n,level,answer,explanation,source,wall_now()])?;Ok(())
}
pub fn link_photo(db:&Connection,hash:&str,id:i64,how:&str)->Result<()>{
    db.execute("INSERT OR REPLACE INTO photos(sha256,paper_id,how,at) VALUES(?,?,?,?)",params![hash,id,how,wall_now()])?;Ok(())
}
pub fn query(raw:&str)->String{
    let unique:HashSet<_>=WORD.find_iter(raw).map(|m|m.as_str().to_ascii_lowercase()).filter(|w|w!="author"&&!STOP.contains(&w.as_str())).collect();
    let mut sorted=unique.into_iter().collect::<Vec<_>>();sorted.sort_by(|a,b|b.len().cmp(&a.len()).then(a.cmp(b)));
    sorted.iter().take(24).map(|w|format!("\"{w}\"")).collect::<Vec<_>>().join(" OR ")
}
pub fn find(db:&Connection,raw:&str,hash:&str,keywords:Option<&str>,include_public:bool)->Result<Value>{
    let by_photo:Vec<i64>=if hash.is_empty(){Vec::new()}else{db.prepare("SELECT paper_id FROM photos WHERE sha256=?")?.query_map([hash],|r|r.get(0))?.collect::<rusqlite::Result<_>>()?};
    let mut ids=by_photo.clone();let words=query(keywords.unwrap_or(raw));
    if !words.is_empty(){
        let skip=if include_public{""}else{" AND papers.source<>'public_print'"};
        let sql=format!("SELECT papers_fts.rowid FROM papers_fts JOIN papers ON papers.id=papers_fts.rowid WHERE papers_fts MATCH ?{skip} ORDER BY rank,papers_fts.rowid LIMIT 5");
        for id in db.prepare(&sql)?.query_map([words],|r|r.get(0))?{let id=id?;if !ids.contains(&id){ids.push(id)}}
    }
    let(mut candidates,mut keys,mut analyses,mut levels)=(Vec::new(),json!({}),json!({}),json!({}));
    for id in ids{
        let Some((body,analysis,source,kind,title))=db.query_row("SELECT candidate,analysis,source,kind,title FROM papers WHERE id=?",[id],|r|Ok((r.get::<_,String>(0)?,r.get::<_,Option<String>>(1)?,r.get::<_,String>(2)?,r.get::<_,Option<String>>(3)?,r.get::<_,Option<String>>(4)?))).optional()?else{continue};
        if source=="public_print"&&!include_public{continue}
        let hint=format!("bank:{id}");let mut candidate:Value=serde_json::from_str(&body)?;candidate["hint_id"]=json!(hint);candidate["bank_source"]=json!(source);
        if source=="verified_papers.json"{candidate["verified_kind"]=json!(kind);candidate["verified_title"]=json!(title)}
        candidates.push(candidate);
        let mut best=Vec::<(String,usize,String)>::new();let mut indexes=HashMap::new();
        for row in db.prepare("SELECT number,level,answer FROM items WHERE paper_id=?")?.query_map([id],|r|Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?,r.get::<_,String>(2)?)))?{
            let(n,level,ans)=row?;let rank=LEVELS.iter().position(|l|*l==level).ok_or("invalid paper bank answer level")?;
            if let Some(&i)=indexes.get(&n){let old:&mut(String,usize,String)=&mut best[i];if rank<old.1{old.1=rank;old.2=ans}}
            else{indexes.insert(n.clone(),best.len());best.push((n,rank,ans));}
        }
        if !best.is_empty(){
            best.sort_by_key(|(n,_,_)|n.parse::<i64>().unwrap_or(0));
            keys[&hint]=json!(best.iter().map(|(n,_,a)|format!("{n}.{a}")).collect::<Vec<_>>().join("；"));
            let ranks:BTreeSet<_>=best.iter().map(|b|b.1).collect();levels[&hint]=json!(ranks.into_iter().map(|n|LEVELS[n]).collect::<Vec<_>>());
        }
        if let Some(analysis)=analysis.filter(|s|!s.is_empty()){analyses[&hint]=json!(analysis)}
    }
    let(mut matches,longest)=matching::confirm(raw,&candidates);
    for id in by_photo{
        let hint=format!("bank:{id}");let Some(c)=candidates.iter().find(|c|c["hint_id"]==hint)else{continue};
        let pos=matches.iter().position(|m|m["candidate_id"]==hint).unwrap_or_else(||{matches.push(json!({"candidate_id":hint,"mapping":"同一张照片此前已确认为此卷","reason":"照片内容哈希与库中此卷的原图一致"}));matches.len()-1});
        let m=&mut matches[pos];m["exact_photo"]=json!(true);
        if c["bank_source"]=="verified_papers.json"&&!s(&c["passage"]).is_empty()&&c["full_print_pages"].as_array().is_some_and(|vs|vs.iter().any(|v|v==hash)){m["verified_print"]=json!(true)}
    }
    Ok(json!({"matches":matches,"candidates":candidates,"keys":keys,"analyses":analyses,"levels":levels,"longest":longest}))
}
pub fn remember(db:&mut Connection,c:&Value,key:&str,analysis:&str,hash:&str,how:&str)->Result<i64>{
    let digest=c["text_sha256"].as_str().filter(|v|!v.is_empty()).map(str::to_owned).unwrap_or_else(||sha(s(&c["text"])));
    let mut clean=c.clone();if let Some(v)=clean.as_object_mut(){v.shift_remove("hint_id");v.shift_remove("bank_source");}
    let tx=db.transaction()?;let id=upsert(&tx,&format!("zyb:{digest}"),&clean,"","",analysis,"zyb")?;
    for(n,a)in crate::answer_flow::keys::parse_key(key).as_object().into_iter().flatten(){put_item(&tx,id,n,s(a),"","original_key","zyb")?;}
    if !hash.is_empty(){link_photo(&tx,hash,id,how)?}tx.commit()?;Ok(id)
}
pub fn remember_public(db:&mut Connection,hit:&Value,raw:&str,second:&str,hash:&str,was_verified:bool)->Result<Option<i64>>{
    let body=s(&hit["printed_body"]);if lookup::verified_body(body).is_empty()||!allowed(s(&hit["url"]))||lookup::excerpt(body,raw,second,was_verified).0.is_empty(){return Ok(None)}
    let mut prov=json!({});for key in ["url","document","page","question_id","pdf_sha"]{if !hit[key].is_null(){prov[key]=hit[key].clone()}}
    let mut sorted=prov.clone();sorted.sort_all_objects();
    let mut ascii=String::new();for c in spaced_json(&sorted).chars(){if c.is_ascii()&&(c as u32)<127{ascii.push(c)}else{for u in c.encode_utf16(&mut [0u16;2]){write!(ascii,"\\u{u:04x}")?;}}}
    let identity=sha(ascii);let digest=sha(body);let mut candidate=json!({"text":body,"text_sha256":digest,"printed_body":body});candidate.as_object_mut().unwrap().extend(prov.as_object().unwrap().clone());
    let tx=db.transaction()?;let id=upsert(&tx,&format!("public:{identity}:{digest}"),&candidate,"","","","public_print")?;
    if !hash.is_empty(){link_photo(&tx,hash,id,"公开印刷原文逐字确认")?}tx.commit()?;Ok(Some(id))
}
