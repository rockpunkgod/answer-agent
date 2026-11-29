use fancy_regex::Regex as Fancy;
use regex::Regex;
use std::collections::BTreeSet;
use std::sync::LazyLock;

static MENTION: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[@＠][^\s\x1c-\x1f]+").unwrap());
static FILLER: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"老师|同学|您|你|呀|啊|啦|呢|哒|哈+|~|～").unwrap());
static THANKS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
    r"\A(?:嗯+|恩+|哦+|噢+|喔+|好+|好滴|好嘞|好吧|行|可以|收到|明白|懂|知道|了解|谢+|感谢|多谢|辛苦|ok(?:ay)?|ok+|嗯呢|是的?|对|thanks?|thankyou|thx|了|的)+\z").unwrap()
});
static ARABIC: LazyLock<Fancy> = LazyLock::new(|| {
    Fancy::new(
    r#"(?<![\d./:：])(\d{1,3})(?:[\s\x1c-\x1f]*[-~—–到至][\s\x1c-\x1f]*(\d{1,3}))?(?![\d./:：%"”″]|[\s\x1c-\x1f]*[分道篇处张页点年月日人秒])"#).unwrap()
});
static CHINESE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"第([一二三四五六七八九十]{1,4})[\s\x1c-\x1f]*[题空]").unwrap());
static QUOTE: LazyLock<Fancy> = LazyLock::new(|| {
    Fancy::new(r"\A[\s\x1c-\x1f]*([^\s\x1c-\x1f()（）:：]{1,30})[(（]\1[)）][\s\x1c-\x1f]*[:：]")
        .unwrap()
});
static DECIMAL: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\A\d\z").unwrap());

pub fn bare_ack(text: &str) -> bool {
    if text.contains(['?', '？', '吗', '不', '没']) {
        return false;
    }
    let lower = MENTION
        .replace_all(text, "")
        .replace("[表情]", "好")
        .to_lowercase();
    // Python's Unicode word characters excluding '_' are letters and numbers.
    // Rust char::is_alphabetic includes some combining marks, so use categories.
    static OTHER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^\p{L}\p{N}]+").unwrap());
    let words = OTHER.replace_all(&lower, "");
    THANKS.is_match(&FILLER.replace_all(&words, ""))
}

fn decimal(ch: char) -> u32 {
    if let Some(n) = ch.to_digit(10) {
        return n;
    }
    // Unicode decimal digits are assigned in consecutive groups of ten.
    let mut first = u32::from(ch);
    while let Some(prev) = first.checked_sub(1).and_then(char::from_u32) {
        if !DECIMAL.is_match(prev.encode_utf8(&mut [0; 4])) {
            break;
        }
        first -= 1;
    }
    (u32::from(ch) - first) % 10
}

fn numeric(text: &str) -> u32 {
    text.chars().fold(0, |a, ch| a * 10 + decimal(ch))
}

fn chinese(text: &str) -> Option<u32> {
    fn digit(s: &str) -> Option<u32> {
        if s.chars().count() != 1 {
            return None;
        }
        "一二三四五六七八九"
            .chars()
            .position(|c| s.starts_with(c))
            .map(|i| i as u32 + 1)
    }
    if let Some((tens, ones)) = text.split_once('十') {
        Some(digit(tens).unwrap_or(1) * 10 + digit(ones).unwrap_or(0))
    } else {
        digit(text)
    }
}

pub fn question_numbers(text: &str) -> Result<BTreeSet<u32>, fancy_regex::Error> {
    let mut numbers = BTreeSet::new();
    for capture in ARABIC.captures_iter(text) {
        let capture = capture?;
        let start = numeric(&capture[1]);
        let end = capture.get(2).map_or(start, |m| numeric(m.as_str()));
        numbers.insert(start);
        if end >= start && end - start <= 20 {
            numbers.extend(start..=end);
        }
    }
    for capture in CHINESE.captures_iter(text) {
        if let Some(n) = chinese(&capture[1]) {
            numbers.insert(n);
        }
    }
    Ok(numbers)
}

pub fn quoted_text(text: &str) -> Result<bool, fancy_regex::Error> {
    QUOTE.is_match(text)
}

pub fn settled_numbers(text: &str) -> Result<BTreeSet<u32>, fancy_regex::Error> {
    let mut numbers = BTreeSet::new();
    for sentence in text.split(['。', '！', '!', '？', '?', '；', ';', '\n']) {
        if ["明白了", "懂了", "会了", "不用讲", "不用看", "没问题了"]
            .iter()
            .any(|s| sentence.contains(*s))
            && !["为什么", "为啥", "怎么", "吗", "不懂", "没懂"]
                .iter()
                .any(|s| sentence.contains(*s))
        {
            numbers.extend(question_numbers(sentence)?);
        }
    }
    Ok(numbers)
}
