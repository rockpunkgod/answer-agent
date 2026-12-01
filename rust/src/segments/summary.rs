use fancy_regex::Regex;
use std::sync::LazyLock;

const NUMBER: &str =
    r"(?<!\d)第?\s*(\d{1,3})(?!\d|(?:s|st|nd|rd|th)\b)\s*(?:空|题|小题)?\s*[是选填为:：.、]?\s*";
const FILL: &str = r"[A-Za-z][A-Za-z'’/／ \t-]*";
pub(crate) static ITEM: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!("{NUMBER}{}", r"(待定|(?:[A-G](?![A-Za-z]))?\s*[\.．]?\s*(?:[A-Za-z][A-Za-z'’\-]*(?:\s+[A-Za-z][A-Za-z'’\-]*){0,3})?)")).unwrap()
});
static GRAMMAR: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!("{NUMBER}(待定|{FILL}(?:(?:或者|或)\\s*{FILL})*)")).unwrap()
});
static SECTION: LazyLock<regex::Regex> =
    LazyLock::new(|| regex::Regex::new(r"(巩固|拓展|基础|提高)(?:练习)?\s*\z").unwrap());
static SLASH: LazyLock<regex::Regex> = LazyLock::new(|| regex::Regex::new(r"\s*[/／]\s*").unwrap());

pub fn summary_items(
    text: &str,
    scoped: bool,
    grammar: bool,
    alternatives: bool,
) -> Result<Vec<(String, String, String)>, String> {
    let mut result = Vec::new();
    for item in (if grammar { &*GRAMMAR } else { &*ITEM }).captures_iter(text) {
        let item = item.map_err(|e| e.to_string())?;
        let start = item.get(0).unwrap().start();
        let mut number = item[1].to_owned();
        let answer = item[2].trim();
        if answer.is_empty() {
            continue;
        }
        let letter = !grammar
            && matches!(answer.as_bytes().first(), Some(b'A'..=b'G'))
            && !answer
                .as_bytes()
                .get(1)
                .is_some_and(u8::is_ascii_alphabetic);
        let (letter, words) = if letter {
            (&answer[..1], answer[1..].trim_matches([' ', '.', '．']))
        } else {
            ("", answer)
        };
        let mut words = words.to_owned();
        if alternatives && letter.is_empty() {
            if let Some(full) = GRAMMAR
                .captures_from_pos(text, start)
                .map_err(|e| e.to_string())?
                && full.get(0).unwrap().start() == start
                && full[2].contains(['/', '／'])
            {
                words = SLASH.replace_all(full[2].trim(), "/").into_owned();
            }
        }
        if scoped && let Some(section) = SECTION.captures(&text[..start]) {
            number.insert_str(0, &section[1]);
        }
        result.push((number, letter.to_owned(), words));
    }
    Ok(result)
}
