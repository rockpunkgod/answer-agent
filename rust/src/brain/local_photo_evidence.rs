use answer_vision::{detector::PageOcr, localized_print::Recheck};
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};

pub(super) fn notes(
    ocr: &mut PageOcr,
    kind: &str,
    pages: &[&Value],
    wanted: &BTreeSet<u32>,
) -> String {
    if wanted.is_empty()
        || wanted.len() > 15
        || pages.len() > 4
        || !matches!(kind, "完形填空" | "七选五" | "语法填空")
    {
        return String::new();
    }
    let mut localized = BTreeMap::<u32, BTreeSet<String>>::new();
    for page in pages {
        let Some(path) = page["image_path"].as_str().filter(|v| !v.is_empty()) else {
            continue;
        };
        let Ok(source) = Recheck::open(ocr, Path::new(path)) else {
            continue;
        };
        let data:Vec<(u32,String)>=match kind {
            "完形填空"=>source.cloze_options(ocr,wanted).unwrap_or_default().into_iter().map(|(n,words)|{
                let words="ABCD".chars().zip(words).map(|(l,w)|format!("{l}. {w}")).collect::<Vec<_>>().join(" | ");
                (n,format!("第{n}空原图同一印刷行的选项：{words}"))
            }).collect(),
            "七选五"=>source.gap_ink(ocr,wanted).unwrap_or_default().into_iter().map(|(n,(black,red))|
                (n,format!("第{n}空同一横线上的笔迹：原写 {black}，红笔另写 {red}。红笔只作为卷面线索，答案仍按原文和选项核对。"))).collect(),
            _=>source.blank_rows(wanted).into_iter().map(|(n,text)|(n,format!("第{n}题原图横线位置：{text}"))).collect()
        };
        for (number, text) in data {
            localized.entry(number).or_default().insert(text);
        }
    }
    localized
        .into_values()
        .filter(|rows| rows.len() == 1)
        .flatten()
        .collect::<Vec<_>>()
        .join("\n")
}
