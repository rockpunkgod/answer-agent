use super::{
    reading::WRITING,
    writing::{OBJECTIVE, current_photos, writing_intent},
    *,
};
use crate::intake_text::{question_numbers, quoted_text};
use regex::Regex;
use std::{collections::HashSet, path::Path, sync::LazyLock};
static EXERCISE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"语法填空|完形|七选五|阅读理解|阅读下面|[（(]\s*\d{1,3}\s*[)）]|\b\d{1,3}\s*[.．]\s*_|_{3,}").unwrap()
});
static OPTIONS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"([A-D])\s*[.．、]").unwrap());
static KEY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"参考答案|正确答案|答案[:：与]|【答案】|【解析】|解析[:：]|答案解析").unwrap()
});
static KNOWS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"答案|正确|解析|错了|做错|不对|应该(?:是|选|填)|标答").unwrap());
static MEANING: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"什么意思|怎么翻译|翻译|单词|短语|词组|读音|发音").unwrap());
fn exercise(p: &Value) -> bool {
    let text = s(&p["text"]);
    EXERCISE.is_match(text)
        || OPTIONS
            .captures_iter(text)
            .filter(|m| {
                let start = m.get(0).unwrap().start();
                start == 0 || !text.as_bytes()[start - 1].is_ascii_alphabetic()
            })
            .map(|m| m[1].as_bytes()[0])
            .collect::<HashSet<_>>()
            .len()
            >= 3
}
fn words(q: &Value, own: bool) -> WorkResult<String> {
    let mut out = vec![];
    for p in items(&q["parts"]) {
        if p["kind"] == "text" && (!own || p["role"] != "context") && !quoted_text(s(&p["text"]))? {
            out.push(s(&p["text"]));
        }
    }
    Ok(out.join(" "))
}
pub fn marking_check(
    store: &Store,
    st: &Settings,
    row: &Value,
    q: &Value,
    ink: &mut impl FnMut(&Path) -> Option<bool>,
) -> WorkResult<bool> {
    let cfg = &st.values;
    if !truthy(&cfg["u2_enabled"])
        || !truthy(&cfg["ungraded_reply"])
        || (s(&cfg["ungraded_text"]).trim().is_empty()
            && s(&cfg["marks_confirm_text"]).trim().is_empty())
        || q["intent"]["category"] != 1
        || truthy(&q["resend"])
        || store
            .get(&format!("marks_confirmed:{}", qid(row)?))?
            .as_ref()
            .is_some_and(truthy)
    {
        return Ok(false);
    }
    let photos = items(&q["parts"])
        .iter()
        .filter(|p| p["kind"] == "image" && p["role"] != "context")
        .collect::<Vec<_>>();
    if photos.is_empty() || writing_intent(q) {
        return Ok(false);
    }
    let own = words(q, true)?;
    let r = &q["reading"];
    if if truthy(r) {
        truthy(&r["knows_result"]) || truthy(&r["writing"]) || truthy(&r["asks_meaning"])
    } else {
        KNOWS.is_match(&own) || MEANING.is_match(&own) || WRITING.is_match(&own)
    } {
        return Ok(false);
    }
    if photos.iter().any(|p| {
        let t = s(&p["text"]);
        WRITING.is_match(t) && !OBJECTIVE.is_match(t) || KEY.is_match(t)
    }) || !photos.iter().any(|p| exercise(p))
    {
        return Ok(false);
    }
    Ok(photos.iter().all(|p| {
        p["image_path"]
            .as_str()
            .filter(|s| !s.is_empty())
            .and_then(|s| ink(Path::new(s)))
            == Some(false)
    }))
}
/// Return the exact photo subset used for U2, including named questions that carry coloured ink.
pub fn grading_photos(
    store: &Store,
    row: &Value,
    q: &Value,
    pending_writing: bool,
    ink: &mut impl FnMut(&Path) -> Option<bool>,
) -> WorkResult<Vec<Value>> {
    let id = qid(row)?;
    let catalog = items(&q["image_catalog"]);
    let objective = |p: &&Value| {
        let t = s(&p["text"]);
        !WRITING.is_match(t) || OBJECTIVE.is_match(t)
    };
    let mut photos = if pending_writing || writing_intent(q) {
        if OBJECTIVE.is_match(&writing::words(q)) {
            current_photos(q).into_iter().filter(objective).collect()
        } else {
            Vec::new()
        }
    } else {
        catalog.iter().filter(objective).collect::<Vec<_>>()
    };
    if truthy(&q["marking_check"]) {
        photos = catalog.iter().filter(|p| p["question_id"] == id).collect();
    } else {
        let r = &q["reading"];
        let skip = truthy(&q["resend"])
            || if truthy(r) {
                truthy(&r["explain"]) && !truthy(&r["find_wrong"])
            } else {
                !question_numbers(&words(q, false)?)?.is_empty()
            };
        if skip {
            photos.retain(|p| {
                p["question_id"] == id
                    && p["image_path"]
                        .as_str()
                        .is_some_and(|s| !s.is_empty() && ink(Path::new(s)) == Some(true))
            });
            if !photos.is_empty() {
                event(
                    store.connection(),
                    &iso(),
                    "INFO",
                    &format!(
                        "学生点了题号，照片上有批改笔迹，仍看图读订正（{} 张）",
                        photos.len()
                    ),
                    row,
                )?;
            }
        }
    }
    Ok(photos.into_iter().cloned().collect())
}
pub fn settle(store: &Store, st: &Settings, row: &Value, grading: &Value) -> WorkResult<bool> {
    let photos = items(&grading["images"]);
    if photos.is_empty()
        || photos
            .iter()
            .any(|p| p["status"] != "GRADED" || p["red_marks"].as_i64().unwrap_or(0) > 0)
    {
        return Ok(false);
    }
    let marked = photos.iter().any(|p| truthy(&p["has_unassigned_marks"]))
        || photos
        .iter()
        .flat_map(|p| items(&p["materials"]))
        .flat_map(|m| items(&m["items"]))
        .any(|i| matches!(s(&i["mark"]), "对" | "错" | "看不清"));
    let (kind, key, note) = if marked {
        (
            "确认批改",
            "marks_confirm_text",
            "看到了批改或改写痕迹，先确认改后的答案",
        )
    } else {
        ("请先批改", "ungraded_text", "没有批改也没给答案")
    };
    let text = s(&st.values[key]).trim();
    if text.is_empty() {
        return Ok(false);
    }
    if store.connection().execute("UPDATE questions SET status='ANSWERED',kind=?,answer=?,answer_messages=NULL,summary='',check_note=?,plan='[]',ack_state='SKIPPED' WHERE id=? AND status='CLASSIFYING' AND updated_at IS ?",params![kind,text,note,qid(row)?,row["updated_at"].as_f64()])?!=0{
        let why=if marked{"有批改或改写痕迹，先确认改后的答案"}else{"没有批改、也没给答案，直接回复"};
        event(store.connection(),&iso(),"INFO",&format!("{}：{} 的题{why}“{text}”",s(&row["group_name"]),s(&row["student"])),row)?;
    }
    Ok(true)
}
