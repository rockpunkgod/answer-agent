//! Evaluate frozen draft receipts and local paper evidence on a private snapshot.
use answer_autopilot::answer_flow::{cloze,evidence,keys,repairs,verdict};
use serde_json::{Value,json};
use std::{collections::BTreeSet,path::PathBuf,fs};
fn s<'a>(v:&'a Value,k:&str)->&'a str{v[k].as_str().unwrap_or("")}
fn main()->Result<(),Box<dyn std::error::Error>>{let root=PathBuf::from(std::env::args_os().nth(1).ok_or("snapshot directory")?);
 if !root.join("answer-evidence-replay-only").is_file(){return Err("private snapshot marker missing".into())}
 let cases:Value=serde_json::from_slice(&fs::read(root.join("input.json"))?)?;let mut all=vec![];
 for c in cases.as_array().ok_or("case array")?{let q=&c["q"];let t=&c["t"];let nums=c["numbers"].as_array().unwrap().iter().filter_map(Value::as_str).map(str::to_owned).collect::<BTreeSet<_>>();let body=s(c,"body");let sum=s(c,"summary");let images=t["images"].as_array().cloned().unwrap_or_default();let selected=q["image_catalog"].as_array().into_iter().flatten().filter(|p|images.contains(&p["image_number"])).collect::<Vec<_>>();let grammar=s(t,"type")=="语法填空";
 let mut r=json!({"options":answer_autopilot::answer_flow::options::issues(q,t,sum,body)?.into_iter().map(|i|(i.0,i.1,i.2,i.3)).collect::<Vec<_>>(),"pages":evidence::task_pages(q,t),"rows":evidence::printed_rows(&evidence::task_pages(q,t)),"missing":evidence::missing_targets(s(t,"targets"),sum),"summary":keys::summary_answers(sum,grammar),"grade":evidence::task_grading(q,t),"corrections":verdict::corrections(q,t,false),"reviewed":verdict::corrections(q,t,true),"keys":cloze::reference_keys(q,t),"cloze_notes":cloze::verified_notes(q,t),"ink":evidence::reviewed_ink_notes(q,t),"events":repairs::reading_events(q,t),"repair":repairs::repair_printed_draft(q,t,body,sum),"grammar":evidence::grammar_blank_evidence(&q["image_catalog"],&q["cleaned_images"],&t["images"],&nums,s(t,"material")),"answers":keys::task_keys(q,t),"note":verdict::key_note(q,t,sum),"scope":evidence::checked_print_rows(&selected,s(t,"type"),&nums,"")});
 if t["type"]=="语法填空"{use answer_autopilot::answer_flow::grammar_review as grammar;r["grammar_review"]=json!([grammar::paragraphs(body),grammar::quotes(body,&r["grammar"]),grammar::conflicts(body,sum,&r["grammar"],&Default::default())?]);}
 #[cfg(feature="native-ocr")]
 if let Some(raw)=c["wrong_batch_draft"].as_str(){
    r["wrong_batch_plan"]=json!(answer_vision::checked_papers::wrong_batches::plan(q));
    r["wrong_batch_restored"]=json!(answer_autopilot::answer_flow::grammar_review::restore_wrong_batch(q,t,raw));
 }
 r["followup"]=answer_autopilot::answer_flow::followup::summary(q,t,body,sum).into();
 if t["type"]=="七选五"{let(mut exam,scope)=(t.clone(),&nums);let (items,facts)=answer_autopilot::answer_flow::gap_review::prepare(q,&mut exam,scope);let disputes=answer_autopilot::answer_flow::gap_review::conflicts(body,sum,&items,&facts)?;r["gap"]=json!([items,facts,disputes]);}
 if c["paper"]==true{let material=evidence::material_items(q,t,&nums)?;r["paper"]=material.clone();r["proof"]=json!(evidence::source_text(&material));}
 if let (Some(n),Some(model)) = (c["blind_reading_number"].as_str(),c["blind_model"].as_str()) && t["type"] == "阅读理解" && r["paper"].get(n).is_some() {
     let item = json!({n: r["paper"][n]});
     let ballot = answer_autopilot::answer_flow::semantic::ballot::prepare(&item, model, false)?;
     r["blind_request"] = ballot.request.clone();
     if let Some(raw) = c["blind_reading_rows"].as_array() {
         let findings = ballot.findings(&item, raw);
         let mut reviewed = t.clone();
         reviewed["_semantic_items"] = item;
         reviewed["_independent_reading"] = json!({n: findings[n]["letter"]});
         r["blind_findings"] = findings;
         let repaired = r["repair"][0].as_str().unwrap_or(body);
         r["followup_body"] = answer_autopilot::answer_flow::followup::finish_reading_choice(&reviewed,repaired,sum).into();
     }
 }
 let mut alignments=vec![];for rec in q["search_result"]["images"].as_array().into_iter().flatten(){if let Some(p)=selected.iter().find(|p|p["image_number"]==rec["image"]){for cand in keys::candidates_for(rec,Some(t)){alignments.push(evidence::align::align(cand,s(p,"text")));}}}r["align"]=json!(alignments);
 all.push(r);
 }fs::write(root.join("output.json"),serde_json::to_vec(&all)?)?;Ok(())}

