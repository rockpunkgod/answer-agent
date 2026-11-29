//! Exact evidence that an English draft belongs to its printed question.
#[path = "../../../shared/sequence.rs"]
mod sequence;
use regex::Regex;
use sequence::Matcher;
use serde_json::Value;
use std::{
    collections::{BTreeSet, HashMap},
    path::Path,
    sync::LazyLock,
};
static WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[A-Za-z]+").unwrap());
const COMMON: &str = "the and but she her his him they them their you your this that with from what when where then there here have has had was were will would could should said says yes not one two first last next monday tuesday wednesday thursday friday saturday sunday january february march april may june july august september october november december english chinese para paragraph dear yours sincerely mr mrs miss ms dad mum mom papa mama";
pub fn prompt_mark(kind: &str, text: &str) -> bool {
    match kind {
        "应用文" => ["假定你是", "假设你是", "假如你是"]
            .iter()
            .any(|s| text.contains(s)),
        "读后续写" => ["段落开头语", "续写两段"].iter().any(|s| text.contains(s)),
        _ => false,
    }
}
pub fn source_photo(p: &Value) -> bool {
    p["image_path"]
        .as_str()
        .is_some_and(|p| !p.is_empty() && Path::new(p).is_file())
}
fn english(s: &str) -> Vec<String> {
    WORD.find_iter(&s.to_lowercase())
        .map(|m| m.as_str().to_owned())
        .collect()
}
fn matcher<'a>(a: &'a [String], b: &'a [String]) -> Matcher<&'a str> {
    Matcher::from_parts(
        a.iter().map(String::as_str).collect(),
        b.iter().map(String::as_str).collect(),
        false,
    )
}
fn ratio(a: &str, b: &str) -> f64 {
    if a == b {
        return 1.;
    }
    let m = Matcher::new(a, b, true);
    2. * m.blocks().iter().map(|b| b.2).sum::<usize>() as f64 / (m.a.len() + m.b.len()) as f64
}
pub fn story_names(text: &str) -> BTreeSet<String> {
    let tokens = WORD.find_iter(text).map(|m| m.as_str()).collect::<Vec<_>>();
    let lower = tokens
        .iter()
        .filter(|s| s.len() >= 2 && s.bytes().all(|b| b.is_ascii_lowercase()))
        .copied()
        .collect::<BTreeSet<_>>();
    let common = COMMON.split_whitespace().collect::<BTreeSet<_>>();
    let mut repeats = HashMap::new();
    for w in tokens.iter().filter(|w| {
        w.len() >= 3
            && w.as_bytes()[0].is_ascii_uppercase()
            && w.as_bytes()[1..].iter().all(u8::is_ascii_lowercase)
    }) {
        let key = w.to_ascii_lowercase();
        if !lower.contains(key.as_str()) && !common.contains(key.as_str()) {
            *repeats.entry(key).or_insert(0) += 1
        }
    }
    repeats
        .into_iter()
        .filter_map(|(k, n)| (n >= 2).then_some(k))
        .collect()
}
pub fn copied_runs(prompt: &str, draft: &str, size: usize) -> usize {
    let (a, b) = (english(prompt), english(draft));
    if size == 0 {
        return 0;
    }
    let known = a.windows(size).collect::<BTreeSet<_>>();
    let (mut hits, mut i) = (0, 0);
    while i + size <= b.len() {
        if known.contains(&b[i..i + size]) {
            hits += 1;
            i += size
        } else {
            i += 1
        }
    }
    hits
}
pub fn located_starter(prompt: &str, draft: &str) -> bool {
    static LAYOUT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"按.{0,8}格式[^。\n]{0,24}作答[。.:：]?\s*\n").unwrap());
    static DURATION: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\b(?:two|three|four|five|six|seven|eight|nine|ten|twelve|\d+)\s+(?:weeks|months|years)\b").unwrap()
    });
    let Some(m) = LAYOUT.find(prompt) else {
        return false;
    };
    let start = english(prompt[m.end()..].split('\n').next().unwrap_or(""));
    let words = english(draft);
    if words.len() < 48 {
        return false;
    }
    let a = &start[..18.min(start.len())];
    let b = &words[..24];
    let (i, j, n) = matcher(a, b).longest(0, a.len(), 0, b.len());
    if i > 1 || j > 5 || n < 8 {
        return false;
    }
    let src = prompt[..m.start()].to_lowercase();
    let durations = DURATION
        .find_iter(&src)
        .map(|m| m.as_str())
        .collect::<BTreeSet<_>>();
    DURATION
        .find_iter(&words[25..].join(" "))
        .any(|m| durations.contains(m.as_str()))
}
pub fn application_topic(prompt: &str, draft: &str) -> bool {
    static TOPIC: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r#"[（(“"]\s*([A-Za-z][A-Za-z &’'-]{4,72}?)\s*[）)”"]"#).unwrap()
    });
    static BEFORE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[\u{4e00}-\u{9fff}][“”‘’：:，,\s]{0,4}$").unwrap());
    let words = english(draft);
    for t in TOPIC.captures_iter(prompt) {
        if !BEFORE.is_match(&prompt[..t.get(0).unwrap().start()]) {
            continue;
        }
        let keys = english(&t[1]);
        let strong = keys
            .iter()
            .filter(|k| {
                k.len() >= 5
                    && !matches!(
                        k.as_str(),
                        "english"
                            | "school"
                            | "high"
                            | "middle"
                            | "students"
                            | "health"
                            | "life"
                            | "writing"
                            | "dear"
                            | "sincerely"
                            | "topic"
                            | "subject"
                            | "what"
                            | "your"
                            | "with"
                    )
            })
            .collect::<Vec<_>>();
        if keys.len() < 2 || strong.is_empty() {
            continue;
        }
        for (i, x) in words.windows(keys.len()).enumerate().take(25) {
            if x == keys && strong.iter().any(|v| words[i + keys.len()..].contains(*v)) {
                return true;
            }
        }
    }
    false
}
fn section(prompt: &str) -> &str {
    super::shared_sections(prompt).map_or(prompt, |[a, b]| &prompt[a..b])
}
pub fn printed_title(prompt: &str, draft: &str) -> bool {
    static HEAD: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\b[A-Z][a-z]+(?:[ \t]+(?:(?:of|to|a|and|for|in|the)\s+)?[A-Z][a-z]+){2,9}\b")
            .unwrap()
    });
    static EDGE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\n。；：]|专栏\s*$").unwrap());
    let prompt = section(prompt);
    let words = english(draft);
    let dict = english(prompt).into_iter().collect::<BTreeSet<_>>();
    if words.len() < 35
        || words
            .iter()
            .filter(|v| !dict.contains(*v))
            .collect::<BTreeSet<_>>()
            .len()
            < 10
    {
        return false;
    }
    for h in HEAD.find_iter(prompt) {
        let title = english(h.as_str());
        let pre = prompt[..h.start()].trim_end_matches(' ');
        let last = pre
            .char_indices()
            .rev()
            .nth(5)
            .map_or(pre, |(i, _)| &pre[i..]);
        if title.len() < 4 || h.start() > 0 && !EDGE.is_match(last) {
            continue;
        }
        for w in words.windows(title.len()).take(20) {
            let diff = title
                .iter()
                .zip(w)
                .filter(|(a, b)| a != b)
                .collect::<Vec<_>>();
            if diff.is_empty()
                || diff.len() == 1
                    && diff[0].0.len().min(diff[0].1.len()) >= 5
                    && ratio(diff[0].0, diff[0].1) >= 0.88
            {
                return true;
            }
        }
    }
    false
}
/// None leaves the decision to the caller's local model, when that model is configured.
pub fn same_essay(kind: &str, prompt: &str, draft: &str) -> Option<bool> {
    if prompt.trim().is_empty() || draft.trim().is_empty() {
        return None;
    }
    if kind == "读后续写" {
        if located_starter(prompt, draft) {
            return Some(true);
        }
        let names = story_names(prompt);
        let words = english(draft);
        if !names.is_empty()
            && !names.iter().any(|n| {
                words
                    .iter()
                    .any(|w| w.len() >= 3 && n.len().abs_diff(w.len()) <= 1 && ratio(n, w) >= 0.8)
            })
        {
            return Some(false);
        }
        if copied_runs(prompt, draft, 7) >= 2 {
            return Some(true);
        }
    }
    if kind == "应用文"
        && (application_topic(section(prompt), draft) || printed_title(section(prompt), draft))
    {
        return Some(true);
    }
    None
}
pub fn draft_evidence(kind: &str, prompt: &str, page: &Value) -> bool {
    static REFERENCE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"参考答案|参考范文|答案解析|参考例文|Possible [Vv]ersion|[Ss]ample [Aa]nswer")
            .unwrap()
    });
    static SHEET: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"答题[卡区]|黑色字迹|应用文写作").unwrap());
    static DEAR: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\bDear\b").unwrap());
    static END: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?i)\b(?:yours|sincerely)\b").unwrap());
    let text = page["text"].as_str().unwrap_or_default();
    let words = english(text);
    if !source_photo(page)
        || words.len() < 35
        || prompt_mark("应用文", text)
        || prompt_mark("读后续写", text)
        || REFERENCE.is_match(text)
    {
        return false;
    }
    if kind == "应用文" {
        return printed_title(prompt, text)
            || SHEET.is_match(text)
            || DEAR.is_match(text) && END.is_match(text);
    }
    let printed = english(prompt);
    let dict = printed.iter().collect::<BTreeSet<_>>();
    let only = words
        .iter()
        .filter(|w| !dict.contains(*w))
        .collect::<BTreeSet<_>>();
    let matches = matcher(&words, &printed)
        .blocks()
        .into_iter()
        .filter(|b| b.2 >= 4)
        .collect::<Vec<_>>();
    only.len() >= 10
        && matches.iter().map(|b| b.2).sum::<usize>() as f64 <= 0.7 * words.len() as f64
        && (matches.windows(2).any(|p| p[1].0 >= p[0].0 + p[0].2 + 10)
            || located_starter(prompt, text))
}
