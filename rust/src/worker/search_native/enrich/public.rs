use super::{bank, items, text};
use crate::worker::search_native::{self as search, lookup, provider::projection};
use regex::Regex;
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{sync::LazyLock, time::Instant};

pub struct PrintedSources<'a>(pub Option<&'a mut Connection>);
static RESULT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"window\.SearchQuesResult\s*=\s*").unwrap());
static NON_PRINT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?i)<(?:script|style|textarea|input|noscript)\b|\shidden\b|aria-hidden\s*=\s*['"]?true|display\s*:\s*none|visibility\s*:\s*hidden|(?:class|id)\s*=\s*['"][^'"]*(?:answer|analysis|solution|解析|答案|filling)"#).unwrap()
});

impl lookup::Sources for PrintedSources<'_> {
    fn bank(&mut self, raw: &str, digest: &str, keywords: &str) -> Result<Vec<Value>, String> {
        let Some(db) = self.0.as_deref() else {
            return Ok(vec![]);
        };
        let page = bank::find(db, raw, digest, Some(keywords), true).map_err(|e| e.to_string())?;
        Ok(items(&page["candidates"]).to_vec())
    }
    fn remember(
        &mut self,
        hit: &Value,
        raw: &str,
        second: &str,
        digest: &str,
        verified: bool,
    ) -> Result<(), String> {
        if let Some(db) = self.0.as_deref_mut() {
            bank::remember_public(db, hit, raw, second, digest, verified)
                .map_err(|e| e.to_string())?;
        }
        Ok(())
    }
    fn pdf_match(
        &mut self,
        data: &[u8],
        _: &Value,
        raw: &str,
        second: &str,
        material: &str,
        deadline: Instant,
    ) -> Option<Value> {
        let doc = lopdf::Document::load_mem(data).ok()?;
        for idx in doc.get_pages().keys().take(18) {
            if Instant::now() >= deadline {
                return None;
            }
            let Ok(page) = doc.extract_text(&[*idx]) else {
                continue;
            };
            let (exact, _) = lookup::excerpt(&page, raw, second, false);
            if !exact.is_empty() && lookup::named_material(material, &exact) {
                return Some(json!({"text":exact,"page":idx,"material_verified":true}));
            }
        }
        None
    }
    fn public(
        &mut self,
        _title: &str,
        phrase: &str,
        _school: &str,
        _tags: &[String],
        raw: &str,
        second: &str,
        material: &str,
        urls: &[String],
        deadline: Instant,
    ) -> Result<Option<Value>, String> {
        for url in urls.iter().filter(|s| {
            s.split(['?', '#'])
                .next()
                .unwrap_or("")
                .to_ascii_lowercase()
                .ends_with(".pdf")
        }) {
            if let Ok(data) = search::public_get(url, deadline, 16_000_000)
                && let Some(mut hit) =
                    self.pdf_match(&data, &Value::Null, raw, second, material, deadline)
            {
                hit["url"] = json!(url);
                hit["document"] = json!(format!("{url}#page={}", hit["page"]));
                hit["source"] = json!("公开原卷");
                return Ok(Some(hit));
            }
        }
        if phrase.is_empty() || Instant::now() >= deadline {
            return Ok(None);
        }
        let query = form_urlencoded::Serializer::new(String::new())
            .append_pair("xd", "3")
            .append_pair("chid", "4")
            .append_pair("content", phrase)
            .finish();
        let url = format!("https://www.chujuan.cn/question/search?{query}");
        let data = search::public_get(&url, deadline, 2_500_000)?;
        let body = String::from_utf8_lossy(&data);
        let found = RESULT.find(&body).ok_or("未找到公开试题目录")?;
        let page = serde_json::Deserializer::from_str(&body[found.end()..])
            .into_iter::<Value>()
            .next()
            .transpose()
            .map_err(|e| e.to_string())?
            .ok_or("公开目录为空")?;
        let mut other = None;
        for row in items(&page["questions"]).iter().take(10) {
            if Instant::now() >= deadline {
                break;
            }
            if ![("xd", 3), ("chid", 4)]
                .into_iter()
                .all(|(k, n)| row[k] == n || row[k].as_str() == Some(n.to_string().as_str()))
            {
                continue;
            }
            let html = text(row, "question_text");
            if html.is_empty() || NON_PRINT.is_match(html) {
                continue;
            }
            let printed = projection::parse_html(html).0;
            let (exact, _) = lookup::excerpt(&printed, raw, second, false);
            if exact.is_empty() {
                continue;
            }
            let mut hit = json!({"source":"公开同篇试题","url":url,"question_id":row["question_id"],"text":exact,"query":phrase});
            if !lookup::verified_body(&printed).is_empty() {
                hit["printed_body"] = printed.as_str().into();
            }
            if lookup::named_material(material, &printed) {
                return Ok(Some(hit));
            }
            hit["source_only"] = true.into();
            other.get_or_insert(hit);
        }
        Ok(other)
    }
}
