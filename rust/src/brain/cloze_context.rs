//! Locate a numbered blank and retain nearby text from the same photograph.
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
        if prefix.chars().any(|c| {
            !c.is_whitespace()
                && !matches!(
                    c,
                    '.' | ','
                        | '!'
                        | '?'
                        | '"'
                        | '“'
                        | '”'
                        | '\''
                        | '‘'
                        | '’'
                        | ':'
                        | ';'
                        | '—'
                        | '-'
                        | '_'
                        | '＿'
                )
        }) {
            continue;
        }
        if candidate.is_some() {
            return None;
        }
        let end = (i + right.len() + 14).min(tokens.len() - 1);
        let end = tokens.get(end + 1).map_or(text.len(), |next| next.start());
        let excerpt = text[start..end].trim_start_matches([' ', '\t', '_', '＿']);
        candidate = Some(excerpt.trim_end().to_owned());
    }
    candidate
}
