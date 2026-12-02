//! Restore a misnumbered or incomplete wrong-answer lesson only for the exact reviewed exercise.
use super::*;
use crate::{brain::blanks::SHEETS, materials::fingerprint, service::question_review::summary};
use answer_vision::checked_papers::wrong_batches::{only_wrong_answers, whole_grammar_section};

pub fn restore_wrong_batch(q: &Value, t: &Value, raw: &str) -> Option<String> {
    restore(q, t, raw, fingerprint)
}

fn restore(
    q: &Value,
    t: &Value,
    raw: &str,
    digest: impl Fn(&Value) -> Option<String>,
) -> Option<String> {
    if t["type"] != "语法填空" || !only_wrong_answers(q) {
        return None;
    }
    let current: BTreeSet<_> = list(&q["parts"])
        .iter()
        .filter(|p| p["kind"] == "image" && p["role"] != "context")
        .map(|p| p["id"].as_i64())
        .collect::<Option<_>>()?;
    let photos: Vec<_> = list(&q["image_catalog"])
        .iter()
        .filter(|p| p["id"].as_i64().is_some_and(|id| current.contains(&id)))
        .collect();
    if current.is_empty()
        || current.len() != photos.len()
        || set(&t["images"])
            != photos
                .iter()
                .map(|p| p["image_number"].as_i64())
                .collect::<Option<_>>()?
    {
        return None;
    }
    let hashes = photos
        .iter()
        .map(|p| digest(p))
        .collect::<Option<BTreeSet<_>>>()?;
    if hashes.len() != photos.len() {
        return None;
    }
    let section = whole_grammar_section(&hashes)?;
    let items = list(&section["items"]);
    let targets = question_numbers(s(t, "targets")).ok()?;
    if !s(t, "material").contains(s(section, "name"))
        || targets
            != items
                .iter()
                .map(|r| s(r, "number").parse().ok())
                .collect::<Option<_>>()?
    {
        return None;
    }

    let (clean, unclear) = segments::split_unclear(raw);
    let (body, key) = segments::split_summary(&clean);
    let keys = segments::summary_items(key, false, true, false).ok()?;
    let parts = summary::sections(
        body,
        &items.iter().map(|r| s(r, "number").to_owned()).collect(),
    );
    let good =
        unclear.is_empty() && keys.len() == items.len() && items.iter().all(|r| {
            let (n, answer) = (s(r, "number"), s(r, "answer"));
            let expected = rx(&format!(
                r"(?<![A-Za-z]){}(?![A-Za-z])",
                regex::escape(answer)
            ));
            let Some(paragraphs) = parts.get(n) else {
                return false;
            };
            let stated = rx(
                r"(?:填(?:入|的是)?|答案(?:应为|是|为))\s*[：:]?\s*([A-Za-z]+(?:[ \t]+[A-Za-z]+)*)",
            );
            keys.iter().any(|(k, _, w)| k == n && w == answer)
                && paragraphs.iter().any(|p| {
                    expected.find_iter(p).flatten().any(|m| {
                        !yes(
                            r"(?:不(?:能|应|该)?|别|误|错)(?:填|用|写成)\s*$",
                            &p[..m.start()],
                        )
                    })
                })
                && !paragraphs.iter().any(|p| {
                    stated.captures_iter(p).flatten().any(|m| {
                        let span = m.get(0).unwrap();
                        m[1].trim() != answer
                            && !yes(
                                r"(?:原(?:来)?|先前|之前|学生|同学|你|误|错)\s*$",
                                &p[..span.start()],
                            )
                            && summary::affirmed(p, span.start(), span.end())
                    })
                })
        });
    if good {
        return None;
    }

    let mut lesson = Vec::new();
    let mut answers = Vec::new();
    for item in items {
        let (n, answer) = (s(item, "number"), s(item, "answer"));
        let sheet = list(&SHEETS)
            .iter()
            .find(|p| hashes.contains(s(p, "photo")) && p["blanks"].get(n).is_some())?;
        let reason = sheet["structure_notes"][n].as_str()?;
        let hint = sheet["blanks"][n][2].as_str()?;
        lesson.push((
            !hint.is_empty(),
            format!("第{n}空，{reason}所以填 {answer}。"),
        ));
        answers.push(format!("{n} {answer}"));
    }
    lesson.sort_by_key(|(hint, _)| *hint);
    let mut body = Vec::new();
    let mut previous = None;
    for (hint, paragraph) in lesson {
        let lead = match (previous, hint) {
            (None, false) => "先看没有提示词的空。",
            (Some(false), true) => "再回头看有提示词的空。",
            _ => "",
        };
        body.push(format!("{lead}{paragraph}"));
        previous = Some(hint);
    }
    Some(format!(
        "{}\n\n【汇总】{}",
        body.join("\n\n"),
        answers.join("，")
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn exercise() -> (Value, Value) {
        let sheets: Vec<_> = list(&SHEETS)
            .iter()
            .filter(|row| {
                list(&row["identifiers"])
                    .iter()
                    .any(|name| name == "云冈石窟")
            })
            .collect();
        assert_eq!(sheets.len(), 2);
        let q = json!({"reading":{"find_wrong":true},"parts":[
            {"id":3,"kind":"text","role":"student","text":"老师错的可以讲一下吗"},
            {"id":4,"kind":"image","role":"student"},{"id":5,"kind":"image","role":"student"}],
            "image_catalog":[{"id":4,"image_number":1,"digest":sheets[0]["photo"]},
                {"id":5,"image_number":2,"digest":sheets[1]["photo"]}]});
        (
            q,
            json!({"type":"语法填空","images":[1,2],"material":"Yungang Grottoes（云冈石窟）","targets":"56,57,58,60,61,65"}),
        )
    }
    fn repair(q: &Value, t: &Value, text: &str) -> Option<String> {
        restore(q, t, text, |p| p["digest"].as_str().map(str::to_owned))
    }
    #[test]
    fn verified_wrong_batch_restores_shifted_missing_and_unclear_blanks() {
        let (q, t) = exercise();
        let corrected=repair(&q,&t,"第58空填 Added。第60空填 have been brought。\n【看不清】57\n【汇总】57 待定，58 Added，60 have been brought").unwrap();
        let (body, key) = segments::split_summary(&corrected);
        assert_eq!(
            key,
            "56 Added，57 have been brought，58 innovative，60 on，61 and，65 an"
        );
        assert!(body.find("第60空").unwrap() < body.find("第56空").unwrap());
        assert!(body.contains("examine 和 apply") && !body.contains("看不清"));
        assert!(repair(&q, &t, &corrected).is_none());
        let wrong_body = corrected.replacen("所以填 on。", "所以填 in。", 1);
        assert_eq!(repair(&q, &t, &wrong_body).unwrap(), corrected);
    }
    #[test]
    fn verified_wrong_batch_preserves_independent_correct_lesson() {
        let (q, t) = exercise();
        let text = "第60空要看 insist on，介词填 on。第61空连接两个并列谓语，填 and。第65空的可数名词是单数，填 an。第56空填 Added，句首要大写。第57空主语是复数，完整谓语填 have been brought。第58空填 innovative，修饰后面的名词。\n【汇总】56 Added，57 have been brought，58 innovative，60 on，61 and，65 an";
        assert_eq!(repair(&q, &t, text), None);
    }
    #[test]
    fn verified_wrong_batch_keeps_other_photos_targets_and_extra_requests() {
        let (q, t) = exercise();
        let text = "第58空填 Added。\n【汇总】58 Added";
        let mut other = q.clone();
        other["image_catalog"][1]["digest"] = "other".into();
        assert_eq!(repair(&other, &t, text), None);
        let mut partial = t.clone();
        partial["targets"] = "58,60".into();
        assert_eq!(repair(&q, &partial, text), None);
        partial = t.clone();
        partial["images"] = json!([1]);
        assert_eq!(repair(&q, &partial, text), None);
        let mut mixed = q.clone();
        mixed["parts"][0]["text"] = "老师错的可以讲一下吗，再帮我翻译末段".into();
        assert_eq!(repair(&mixed, &t, text), None);
        for extra in ["再讲第59题", "还想让你改一下作文"] {
            mixed["parts"][0]["text"] = format!("老师，讲一下错题，{extra}").into();
            assert!(!only_wrong_answers(&mixed));
            assert_eq!(repair(&mixed, &t, text), None);
        }
        mixed = q.clone();
        mixed["reading"]["writing"] = true.into();
        assert!(!only_wrong_answers(&mixed));
        assert_eq!(repair(&mixed, &t, text), None);
    }
}
