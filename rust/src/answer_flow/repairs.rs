use super::*;
use super::evidence::{checked_print_rows,missing_targets,whole_material_name,reading_transcript};
use crate::{planning::quoted::review_kind,config::truthy,service::question_review::summary::conclusions};
use serde_json::json;
use std::collections::HashSet;
fn english(s:&str)->Vec<String>{words("[A-Za-z]+(?:['’][A-Za-z]+)?",s).into_iter().map(|w|w.replace('’',"'")).collect()}
pub fn event_evidence(passage:&str,stem:&str)->String{
    let Some(m)=rx(r"^What did ([A-Z][a-z]+(?: [A-Z][a-z]+)?|he|she|they|the [a-z]+) ([a-z]+)\b([^,?]*?) (?:when|while) (.+?)\?\z").captures(stem.trim()).ok().flatten() else{return String::new()};
    let action=&m[2];if matches!(action,"do"|"have"|"say"|"think"|"feel"){return String::new()}
    let stop=" the her his their was were she they with from that this then had been having being and for while when ";let anchors=english(&m[4]).into_iter().filter(|w|w.len()>=3&&!stop.contains(&format!(" {w} "))).map(|w|if w.ends_with("ing")&&w.len()>=6{w[..w.len()-3].to_string()}else{w}).collect::<HashSet<_>>();if anchors.len()<2{return String::new()}
    let mut subjects=vec![regex::escape(&m[1])];for(r,p)in [("herself","she"),("himself","he"),("themselves","they")]{if english(&m[3]).iter().any(|w|w==r){subjects.push(p.into());}}
    let finding=rx(&format!(r"(?i)\b(?:{})\s+(?:{action}|{action}d|{action}ed|{action}s)\s+that\s+[^.!?;]+",subjects.join("|")));let marker=rx(r"(?i)\b(?:when|while)\b");let line=rx(r"(?<=[.!?])\s+|\n+|\[…\]");let mut matches=vec![];
    for sentence in line.split(passage).flatten().map(|s|s.trim_matches([' ','\t','\r',',',';'])){let Some(mark)=marker.find(sentence).ok().flatten() else{continue};let Some(result)=finding.find(sentence).ok().flatten() else{continue};
        if english(result.as_str()).len()<7||!yes(r#"[.!?][”"]?$"#,sentence)||mark.end()>=result.start(){continue}let ev=&sentence[mark.end()..result.start()];
        if yes(r"(?i)(?:,|\band)\s*$",ev)&&!marker.is_match(ev).unwrap_or(false)&&!yes(r"(?i)\b(?:later|earlier|afterwards?|previously|eventually|before|after|instead|never|not)\b",sentence)&&anchors.is_subset(&english(ev).into_iter().collect()){matches.push(sentence);}
    }if matches.len()==1{matches[0].into()}else{String::new()}
}
pub fn reading_events(q:&Value,t:&Value)->Value{
    let mut found=json!({});if review_kind(t)!="阅读理解"{return found}let want=missing_targets(s(t,"targets"),"").into_iter().collect::<BTreeSet<_>>();if want.is_empty(){return found}
    let imgs=set(&t["images"]);let photos=list(&q["image_catalog"]).iter().filter(|p|p["image_number"].as_i64().is_some_and(|n|imgs.contains(&n))).collect::<Vec<_>>();if photos.iter().filter_map(|p|p["image_number"].as_i64()).collect::<BTreeSet<_>>()!=imgs{return found}
    let Some(sheet)=reading_transcript(&photos,&want,false)else{return found};let passage=list(&sheet["paragraphs"]).iter().filter_map(Value::as_str).collect::<Vec<_>>().join("\n");
    for n in want{let row=&sheet["questions"][&n];let fact=&row["reviewed_event"];if !truthy(fact){continue}let evidence=event_evidence(&passage,s(row,"stem"));if evidence.contains(s(fact,"finding"))&&passage.find(s(fact,"later")).is_some_and(|i|passage.find(&evidence).is_some_and(|j|i>=j+evidence.len()))&&row["options"][s(fact,"choice")]==fact["option"]&&row["options"][s(fact,"marked")]==fact["marked_option"]{found[n]=fact.clone();}}
    found
}
pub fn repair_reading_events(body:&str,summary:&str,facts:&Value,single:bool)->(String,String,BTreeSet<String>){
    let mut body=body.to_owned();let mut sum=summary.to_owned();let mut settled=BTreeSet::new();let marks=rx(r"(?:^|(?<=[,，；;\n]))[ \t]*(?:第\s*)?(\d{1,3})(?!\d)\s*(?:小?题)?\s*[是选填为：:.、]?\s*");let headers=rx(s(&RULES["checked_papers"],"_HEADING"));
    for(n,f)in facts.as_object().into_iter().flatten(){let ms:Vec<_>=marks.captures_iter(&sum).flatten().collect();let rows:Vec<_>=ms.iter().enumerate().filter(|(_,m)|&m[1]==n).map(|(i,m)|(m.get(0).unwrap().end(),ms.get(i+1).map_or(sum.len(),|p|p.get(0).unwrap().start()))).collect();
        let [(a,b)]=rows.as_slice()else{continue};let old=sum[*a..*b].trim_end_matches([' ','\t','\r','\n',',','，','；',';']);let Some(letter)=rx(r"^([A-D])(?![A-Za-z])").find(old).ok().flatten()else{continue};
        let quoted=old[letter.end()..].trim_matches([' ','.','．']).to_lowercase();let right=s(f,"choice");let bad=letter.as_str()!=right||!quoted.is_empty()&&!s(f,"option").to_lowercase().starts_with(&quoted);
        let hs:Vec<_>=headers.captures_iter(&body).flatten().collect();let key=|m:&fancy_regex::Captures<'_>|m.get(1).or_else(||m.get(2)).unwrap().as_str().to_owned();
        let mut spans:Vec<_>=hs.iter().enumerate().filter(|(_,m)|key(m)==*n).map(|(i,m)|(m.get(0).unwrap().start(),hs.get(i+1).map_or(body.len(),|m|m.get(0).unwrap().start()))).collect();
        if hs.is_empty()&&single&&rx(r"(?:第\s*)?(\d{1,3})\s*[题空]").captures_iter(&body).flatten().all(|c|&c[1]==n){spans=vec![(0,body.len())]}
        let [(start,end)]=spans.as_slice()else{continue};if !single&&ms.iter().map(|m|m[1].to_owned()).collect::<BTreeSet<_>>()!=hs.iter().map(key).collect(){continue}
        let raw=&body[*start..*end];let own=rx(r"(?:你(?:提到|说|给出)的?|你们老师(?:说|给出)的?|题旁|手写|红笔|卷旁)[^。！？\n；;]{0,15}?(?:(?:正确)?答案[是为]|[写标]的?是?|选|为)\s*[A-D](?![A-Za-z])").replace_all(raw,"").into_owned();
        let cs=conclusions(std::slice::from_ref(&own),&["PICK","INFERRED","ACCEPTED"]);let wrong=cs.iter().any(|v|v!=right);let key_claim=yes(r"(?:官方|印刷的?|书后)(?:的)?(?:标准)?答案(?:[是为]|选)\s*[A-D]",&own);
        let support=cs.iter().any(|v|v==right)||yes(&format!(r"{right}\s*(?:项)?[^。！？\n]{{0,12}}对得上"),&own);if bad{let end=*a+old.len();sum.replace_range(*a..end,&format!("{right} {}",s(f,"option")));}
        if wrong||key_claim||bad&&!support{let cutoff=*start+raw.trim_end().len();body.replace_range(*start..cutoff,&format!("第{n}题按题干和原文选 {right}。{}",s(f,"explanation")));settled.insert(n.clone());}else if support&&raw.to_lowercase().contains(&s(f,"finding").to_lowercase()){settled.insert(n.clone());}
    }(body,sum,settled)
}
pub fn repair_printed_draft(q:&Value,t:&Value,body:&str,summary:&str)->(String,String){
    if !matches!(s(t,"type"),"阅读理解"|"完形填空"){return(body.into(),summary.into())}
    let wanted=missing_targets(s(t,"targets"),"").into_iter().collect::<BTreeSet<_>>();let sel=set(&t["images"]);let photos:Vec<_>=list(&q["image_catalog"]).iter().filter(|p|p["image_number"].as_i64().is_some_and(|n|sel.contains(&n))).collect();
    if sel.is_empty()||photos.iter().filter(|p|truthy(&p["image_path"])).filter_map(|p|p["image_number"].as_i64()).collect::<BTreeSet<_>>()!=sel{return(body.into(),summary.into())}
    let rows=checked_print_rows(&photos,s(t,"type"),&wanted,whole_material_name(t));
    let (body, summary) = repair_printed_rows(q, t, body, summary, &rows, &wanted);
    if t["type"] == "阅读理解"
        && let Some(sheet) = reading_transcript(&photos, &wanted, false)
    {
        return (repair_reviewed_claims(&body, &wanted, sheet), summary);
    }
    (body, summary)
}

/// Apply only the reviewed assertion for this photograph set and question.
/// Preserve all explanations outside that assertion, including the student's questions.
pub fn repair_reviewed_claims(body: &str, wanted: &BTreeSet<String>, sheet: &Value) -> String {
    let questions = &sheet["questions"];
    let full_article = !wanted.is_empty() && questions.as_object().is_some_and(|rows|
        rows.len() == wanted.len() && wanted.iter().all(|n| rows.contains_key(n)));
    let overview = if full_article { list(&sheet["overview_claim_edits"]) } else { &[] };
    if overview.is_empty() && !wanted.iter().any(|n| truthy(&questions[n]["reviewed_claim_edits"])) {
        return body.into();
    }
    let header = rx(r"(?:第\s*)?(\d{1,3})\s*小?题");
    let mut active = (wanted.len() == 1).then(|| wanted.first().unwrap().clone());
    let reported = rx("原话|学生(?:说|问)|有人(?:说|问)|你(?:问|认为|说过)|上次(?:说|讲)|先前(?:说|讲)|误以为|不能说|假如|假设|如果");
    let mut quote_ends = Vec::new();
    let mut output = String::with_capacity(body.len());
    let mut sentence_end = 0;
    for sentence in body.split_inclusive(['。','？','！','\n']) {
        sentence_end += sentence.len();
        let mut touches_quote = !quote_ends.is_empty();
        let mut outside = String::new();
        for (pos,ch) in sentence.char_indices() {
            let apostrophe = ch == '’'
                && sentence[..pos].ends_with(|c:char| c.is_ascii_alphabetic())
                && sentence[pos+ch.len_utf8()..].starts_with(|c:char| c.is_ascii_alphabetic());
            if quote_ends.last() == Some(&ch) && !apostrophe {
                quote_ends.pop();
                outside.push(' ');
                touches_quote = true;
            } else if let Some(close) = match ch {
                '“' => Some('”'), '‘' => Some('’'), '「' => Some('」'),
                '『' => Some('』'), '"' => Some('"'), _ => None,
            } {
                quote_ends.push(close);
                outside.push(' ');
                touches_quote = true;
            } else if quote_ends.is_empty() {
                outside.push(ch);
            }
        }
        let attribution = reported.find(&outside).ok().flatten();
        let authored = &outside[..attribution.as_ref().map_or(outside.len(), |m|m.start())];
        let numbers: BTreeSet<String> = header.captures_iter(authored).flatten().map(|m|m[1].to_owned()).collect();
        if !numbers.is_empty() {
            active = (numbers.len()==1).then(||numbers.first().unwrap().clone());
        }
        if touches_quote || attribution.is_some() || sentence.contains(['？','?']) {
            output.push_str(sentence);
            continue;
        }
        let rules = active.as_ref().filter(|n| wanted.contains(*n)).map(|n| list(&questions[n]["reviewed_claim_edits"])).unwrap_or_default();
        let trimmed = sentence.trim();
        let leading = sentence.len() - sentence.trim_start().len();
        let edit = rules.iter().chain(overview).find_map(|rule| {
            let hit = rx(s(rule, "pattern")).find(trimmed).ok()??;
            if let Some(expected) = rule["opening_sha256"].as_str() {
                use sha2::{Digest, Sha256};
                // The photographs identify the worksheet, but the speaker may be comparing an older paper.
                // Bind this edit to the reviewed opening, including the sentences preceding the comparison.
                let opening = body[..sentence_end].trim();
                let opening = opening.strip_prefix("同学，").unwrap_or(opening);
                if format!("{:x}", Sha256::digest(opening.as_bytes())) != expected {
                    return None;
                }
            }
            Some((hit.start(), hit.end(), s(rule, "replacement")))
        });
        if let Some((start,end,replacement)) = edit {
            output.push_str(&sentence[..leading+start]);
            output.push_str(replacement);
            output.push_str(&sentence[leading+end..]);
        } else {
            output.push_str(sentence);
        }
    }
    output
}
fn repair_printed_rows(q:&Value,t:&Value,body:&str,summary:&str,rows:&Value,wanted:&BTreeSet<String>)->(String,String){
    let mut out=body.to_owned();let mut sum=summary.to_owned();let pattern=rx(r"(?m)^[ \t]*(?:(?:再|最后|先|接着|接下来)(?:看|做|说|讲|回到)\s*)?第\s*(\d+)\s*(?:小题|题|空)");
    let headers:Vec<_>=pattern.captures_iter(body).flatten().collect();let mut edits=vec![];for(n,row)in rows.as_object().into_iter().flatten(){
        let matching:Vec<_>=headers.iter().enumerate().filter(|(_,m)|&m[1]==n).map(|(i,m)|(m.get(0).unwrap().start(),headers.get(i+1).map_or(body.len(),|m|m.get(0).unwrap().start()))).collect();
        let single = wanted.len() == 1 && wanted.contains(n);
        let (start,end)=if let [(a,b)]=matching.as_slice(){(*a,*b)}else if single&&headers.is_empty(){(0,body.len())}else{continue};
        let part=body[start..end].trim_end();let msg=s(row,"location_explanation");if !msg.is_empty()&&single&&yes("定位|题文同序",s(t,"focus")){
            let para=|v:&Value|{let num=v.as_u64().or_else(||v.as_str().and_then(|s|s.parse().ok())).unwrap_or(0);let chinese=num.checked_sub(1).and_then(|i|"一二三四五六七八九".chars().nth(i as usize)).map(|c|c.to_string()).unwrap_or_else(||num.to_string());format!("第(?:{num}|{chinese})段")};
            let old=para(&row["first_evidence_paragraph"]);let later=format!("(?:{}|末段|最后一段)",para(&row["confirmation_paragraph"]));if yes(&format!("(?:不能|不该)停在{old}|{later}才(?:是能回答|能确定|能选)|必须(?:读|看)到{later}"),part){edits.push((start,start+part.len(),msg));}continue
        }
        let ans=s(row,"reviewed_choice");if ans.is_empty(){continue}
        let disputed_word = s(row, "disputed_word");
        let dispute_explanation = s(row, "dispute_explanation");
        let responds_to_dispute = q["intent"]["category"] == 6
            && single
            && !disputed_word.is_empty()
            && !dispute_explanation.is_empty()
            && list(&q["parts"]).iter().filter(|p| p["kind"]=="text" && p["role"]!="context").any(|p| {
                let words = p["student_text"].as_str().unwrap_or(s(p, "text"));
                yes(&format!(r"(?i)(?<![a-z0-9]){}(?![a-z0-9])", regex::escape(disputed_word)), words)
            });
        let expr=rx(&format!(r"(?:^|(?<=[，,；;\n]))[ \t]*(?:第\s*)?{n}(?:题|空)?\s*[：:.、]?\s*([A-D])(?![a-zA-Z])[^，,；;\n]*"));
        let all=expr.captures_iter(&sum).flatten().collect::<Vec<_>>();
        let replacement = format!("{ans} {}", s(&row["options"],ans));
        match all.as_slice() {
            [mark] => {
                if !responds_to_dispute && &mark[1]==ans && conclusions(&[part.to_owned()],&["PICK"]).iter().all(|a|a==ans){continue}
                let m=mark.get(0).unwrap();
                let start=mark.get(1).unwrap().start();
                let end=m.start()+m.as_str().trim_end().len();
                sum.replace_range(start..end,&replacement);
            }
            [] if responds_to_dispute && (matches!(sum.trim(), "" | "无") || yes(&format!(r"^\s*(?:第\s*)?{n}(?:题|空)?\s*[：:.、]?\s*待定\s*$"), &sum)) => {
                sum = format!("{n} {replacement}");
            }
            _ => continue,
        }
        let explanation = if responds_to_dispute { dispute_explanation } else { s(row,"explanation") };
        edits.push((start,start+part.len(),explanation));
    }
    edits.sort_by_key(|(a,_,_)|*a);for(a,b,text)in edits.into_iter().rev(){out.replace_range(a..b,text)}(out,sum)
}

#[cfg(test)]
mod printed_dispute_tests {
    use super::*;

    #[test]
    fn verified_dispute_uses_student_words_even_if_draft_summary_is_pending() {
        let q = json!({"intent":{"category":6},"parts":[
            {"kind":"text","student_text":"老师这空选walk","text":"第18空原来讲 run"}
        ]});
        let rows = json!({"18":{
            "reviewed_choice":"A","options":{"A":"run","B":"walk"},
            "disputed_word":"walk","dispute_explanation":"两词句法都成立，按上下文选 run。"
        }});
        let t = json!({"focus":"学生质疑原来的解释"});
        let wanted = BTreeSet::from(["18".into()]);
        assert_eq!(
            repair_printed_rows(&q, &t, "旧解释", "18 待定", &rows, &wanted),
            ("两词句法都成立，按上下文选 run。".into(), "18 A run".into())
        );
    }
}

