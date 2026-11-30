//! Retain the continuation of a printed cloze sentence when a marking transcription
//! ends partway through it. Both sides must identify a single numbered blank on its page.
use regex::Regex;
use std::sync::LazyLock;

static TOKEN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[A-Za-z]+(?:['’-][A-Za-z]+)*|[0-9]+").unwrap());

pub(super) fn continuation(number: &str, before: &str, after: &str, text: &str) -> Option<String> {
    let words = |s: &str| {
        TOKEN
            .find_iter(s)
            .map(|m| m.as_str().to_ascii_lowercase())
            .collect::<Vec<_>>()
    };
    let left = words(before);
    let right = words(after);
    if left.len() < 3 || right.len() < 3 {
        return None;
    }
    let tokens: Vec<_> = TOKEN.find_iter(text).collect();
    let left = &left[left.len().saturating_sub(5)..];
    let mut candidate = None;
    for (i, _) in tokens
        .iter()
        .enumerate()
        .filter(|(_, m)| m.as_str() == number)
    {
        if i < left.len() || i + 1 + right.len() >= tokens.len() {
            continue;
        }
        let same = |offset: usize, expected: &[String]| {
            tokens[offset..]
                .iter()
                .zip(expected)
                .all(|(got, w)| got.as_str().eq_ignore_ascii_case(w))
        };
        if !same(i - left.len(), left) || !same(i + 1, &right) {
            continue;
        }
        let start = tokens[i].end();
        let prefix = &text[start..tokens[i + 1].start()];
        // A quote starting on the next line may open a new paragraph after
        // the blank. If OCR dropped the boundary, don't join the two clauses.
        if prefix.contains('\n') && prefix.trim().starts_with(['"', '“', '‘']) {
            continue;
        }
        if prefix.chars().any(|c| {
            !c.is_whitespace()
                && !matches!(
                    c,
                    '.' | ',' | '!' | '?' | '"' | '”' | '\'' | '’' | ':' | ';' | '—' | '-'
                )
        }) {
            continue;
        }
        if candidate.is_some() {
            return None;
        }
        let last = i + right.len();
        let mut end = tokens[last].end();
        for word in tokens.iter().skip(last + 1).take(14) {
            let gap = &text[end..word.start()];
            if !gap.chars().all(char::is_whitespace)
                || gap.matches('\n').count() > 1
                || !word.as_str().as_bytes()[0].is_ascii_alphabetic()
            {
                break;
            }
            end = word.end();
        }
        if end == tokens[last].end() {
            return None;
        }
        candidate = Some(
            text[start..end]
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" "),
        );
    }
    candidate
}
