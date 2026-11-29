use regex::Regex;
use serde_json::Value;
use std::collections::HashMap;
use std::sync::LazyLock;
use unicode_normalization::UnicodeNormalization;

static ALNUM: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[\p{L}\p{N}]$").unwrap());

pub fn text_key(input: &str) -> String {
    let normalized: String = input.nfkc().collect();
    normalized
        .to_lowercase()
        .chars()
        .filter(|c| {
            if c.is_ascii() {
                c.is_ascii_alphanumeric()
            } else if ('一'..='鿿').contains(c) {
                true
            } else {
                ALNUM.is_match(c.encode_utf8(&mut [0; 4]))
            }
        })
        .collect()
}

pub fn norm_name(input: &str) -> String {
    text_key(input)
        .chars()
        .filter(|c| c.is_ascii() || ('一'..='鿿').contains(c))
        .collect()
}

pub fn plain(fingerprint: &str) -> String {
    fingerprint
        .chars()
        .map(|c| match c {
            'l' | '1' | '|' | '!' => 'i',
            '0' => 'o',
            _ => c,
        })
        .collect()
}

pub fn hamming(first: &str, second: &str) -> usize {
    first
        .chars()
        .zip(second.chars())
        .filter(|(a, b)| a != b)
        .count()
        + first.chars().count().abs_diff(second.chars().count())
}

// The ratio in the Python reference is order-sensitive. A longest-common-
// subsequence ratio would change which similar OCR bubbles qualify for a receipt.
struct Matcher {
    a: Vec<char>,
    b: Vec<char>,
    positions: HashMap<char, Vec<usize>>,
}

impl Matcher {
    fn new(first: &str, second: &str, autojunk: bool) -> Self {
        let a: Vec<_> = first.chars().collect();
        let b: Vec<_> = second.chars().collect();
        let mut positions = HashMap::<char, Vec<usize>>::new();
        for (i, ch) in b.iter().enumerate() {
            positions.entry(*ch).or_default().push(i);
        }
        if autojunk && b.len() >= 200 {
            let cutoff = b.len() / 100 + 1;
            positions.retain(|_, indices| indices.len() <= cutoff);
        }
        Self { a, b, positions }
    }

    fn longest(&self, lo: usize, hi: usize, start: usize, end: usize) -> (usize, usize, usize) {
        let mut best = (lo, start, 0);
        let mut prior = HashMap::new();
        for i in lo..hi {
            let mut next = HashMap::new();
            if let Some(indices) = self.positions.get(&self.a[i]) {
                let from = indices.partition_point(|j| *j < start);
                for &j in &indices[from..] {
                    if j >= end {
                        break;
                    }
                    let length = 1 + prior.get(&j).copied().unwrap_or(0);
                    next.insert(j + 1, length);
                    if length > best.2 {
                        best = (i + 1 - length, j + 1 - length, length);
                    }
                }
            }
            prior = next;
        }
        let (mut i, mut j, mut size) = best;
        while i > lo && j > start && self.a[i - 1] == self.b[j - 1] {
            i -= 1;
            j -= 1;
            size += 1;
        }
        while i + size < hi && j + size < end && self.a[i + size] == self.b[j + size] {
            size += 1;
        }
        (i, j, size)
    }

    fn blocks(&self) -> Vec<(usize, usize, usize)> {
        let mut queue = vec![(0, self.a.len(), 0, self.b.len())];
        let mut blocks = Vec::new();
        while let Some((lo, hi, start, end)) = queue.pop() {
            let (i, j, length) = self.longest(lo, hi, start, end);
            if length == 0 {
                continue;
            }
            blocks.push((i, j, length));
            if lo < i && start < j {
                queue.push((lo, i, start, j));
            }
            if i + length < hi && j + length < end {
                queue.push((i + length, hi, j + length, end));
            }
        }
        blocks.sort_unstable();
        let mut merged: Vec<(usize, usize, usize)> = Vec::with_capacity(blocks.len());
        for (i, j, length) in blocks {
            if let Some((a, b, prev)) = merged.last_mut()
                && *a + *prev == i
                && *b + *prev == j
            {
                *prev += length;
            } else {
                merged.push((i, j, length));
            }
        }
        merged
    }
}

pub fn similar(first: &str, second: &str) -> f64 {
    if first.is_empty() || second.is_empty() {
        return 0.0;
    }
    if first == second {
        return 1.0;
    }
    let matcher = Matcher::new(first, second, true);
    let matched: usize = matcher.blocks().iter().map(|b| b.2).sum();
    (2 * matched) as f64 / (matcher.a.len() + matcher.b.len()) as f64
}

pub fn shared_run(first: &str, second: &str) -> usize {
    let matcher = Matcher::new(first, second, false);
    matcher.longest(0, matcher.a.len(), 0, matcher.b.len()).2
}

pub fn covered(part: &str, whole: &str) -> f64 {
    if part.is_empty() {
        return 0.0;
    }
    let m = Matcher::new(part, whole, false);
    let matched: usize = m
        .blocks()
        .into_iter()
        .map(|b| b.2)
        .filter(|n| *n >= 3)
        .sum();
    matched as f64 / m.a.len() as f64
}

pub fn quote_variant(first: &str, second: &str, long_need: f64, short_need: f64) -> bool {
    if first.is_empty()
        || second.is_empty()
        || (first.matches('|').count() == 1) == (second.matches('|').count() == 1)
    {
        return false;
    }
    let (quote, whole) = if first.contains('|') {
        (first, second)
    } else {
        (second, first)
    };
    let (reply, head) = quote.split_once('|').unwrap_or((quote, ""));
    let (reply, head, whole) = (plain(reply), plain(head), plain(whole));
    let n = reply.chars().count();
    if n < 2 || head.chars().count() < 6 {
        return false;
    }
    let Some(start) = whole.find(&head) else {
        return false;
    };
    if whole[start + head.len()..].chars().count() < n {
        return false;
    }
    let offset = whole
        .char_indices()
        .rev()
        .nth(n - 1)
        .map(|(i, _)| i)
        .unwrap_or(0);
    let tail = &whole[offset..];
    tail == reply || n >= 6 && similar(tail, &reply) >= if n >= 30 { long_need } else { short_need }
}

pub(crate) fn string<'a>(row: &'a Value, key: &str) -> &'a str {
    row[key].as_str().unwrap_or_default()
}

pub fn same(a: &Value, b: &Value, long_need: f64, short_need: f64) -> bool {
    if a["kind"] != b["kind"] || a["side"] != b["side"] {
        return false;
    }
    let (left, right) = (string(a, "sender"), string(b, "sender"));
    if a["side"] == "left"
        && !left.is_empty()
        && !right.is_empty()
        && left != right
        && similar(left, right) < 0.8
    {
        return false;
    }
    let (first, second) = (string(a, "fingerprint"), string(b, "fingerprint"));
    if a["kind"] == "image" {
        return !first.is_empty() && !second.is_empty() && hamming(first, second) <= 40;
    }
    let (x, y) = (plain(first), plain(second));
    if x.is_empty() || y.is_empty() {
        return false;
    }
    let shorter = x.chars().count().min(y.chars().count());
    x == y
        || (shorter >= 6 && similar(&x, &y) >= if shorter >= 30 { long_need } else { short_need })
        || quote_variant(first, second, long_need, short_need)
}

fn covers_at(bubble: &str, sent: &str, threshold: f64) -> bool {
    let (actual, expected) = (text_key(bubble), text_key(sent));
    if actual.is_empty() || expected.is_empty() {
        return false;
    }
    if actual == expected {
        return true;
    }
    let (a, b) = (actual.chars().count(), expected.chars().count());
    b >= 20
        && (a.min(b) as f64 / a.max(b) as f64) >= 0.92
        && similar(&actual, &expected) >= threshold
}

pub fn covers(bubble: &str, sent: &str) -> bool {
    covers_at(bubble, sent, 0.9)
}

pub fn receipt_match(bubble: &Value, sent: &str) -> bool {
    bubble["cut"] != true
        && bubble["side"] == "right"
        && bubble["kind"] != "image"
        && covers_at(string(bubble, "text"), sent, 0.95)
}

pub fn ledger_covers(bubble: &Value, entry: &Value) -> bool {
    let body = string(entry, "text");
    let mut text = string(bubble, "text");
    if text.is_empty() {
        text = string(bubble, "fingerprint");
    }
    if entry["kind"] == "ack" {
        body.trim_start_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
            .starts_with(['@', '＠'])
            && text_key(text) == text_key(body)
    } else {
        covers(text, body)
    }
}

pub fn ack_name_variant(first: &str, second: &str, sender: &str, ack: &str) -> bool {
    let ack = text_key(ack);
    if ack.is_empty() {
        return false;
    }
    let (Some(x), Some(y)) = (
        first.strip_suffix(ack.as_str()),
        second.strip_suffix(ack.as_str()),
    ) else {
        return false;
    };
    let (mut short, mut full) = (x, y);
    if short.chars().count() > full.chars().count() {
        (short, full) = (full, short);
    }
    let n = short.chars().count();
    if n < 2 || full.chars().count() != n + 1 || full != text_key(sender) {
        return false;
    }
    full.char_indices()
        .any(|(i, c)| short.strip_prefix(&full[..i]) == Some(&full[i + c.len_utf8()..]))
}
