//! Reconcile a photographed reading correction with its own printed stem and option.
use crate::{
    checked_papers::{extend, number, remove, rows, text, truthy},
    detector::{PageOcr, Row},
    ink::BoxRect,
    photos::PhotoResult,
    reading_ink::locations,
};
use image::{GrayImage, RgbImage};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet, HashSet},
    sync::LazyLock,
};
mod pixels;
pub(crate) use pixels::percentile;
pub use pixels::{Shape, shape};
static OPTION: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[A-D][.．、]\s*\S").unwrap());
static OPTION_LABEL: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^[A-D][.．、]").unwrap());
static SCORE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^\s*[+＋]\s*\d+(?:[.．]\d*)?\s*$").unwrap());
type Pos = (usize, usize);
fn at(v: &Value, (m, i): Pos) -> &Value {
    &v["materials"][m]["items"][i]
}
fn at_mut(v: &mut Value, (m, i): Pos) -> &mut Value {
    &mut v["materials"][m]["items"][i]
}
pub(crate) fn reading_rows(v: &Value) -> Vec<(i32, Pos)> {
    let mut out = Vec::new();
    for (m, g) in rows(&v["materials"])
        .iter()
        .enumerate()
        .filter(|(_, v)| matches!(text(&v["type"]), "阅读理解" | "其他"))
    {
        for (i, r) in rows(&g["items"]).iter().enumerate() {
            if let Ok(n) = number(r).parse::<u16>() {
                out.push((i32::from(n), (m, i)));
            }
        }
    }
    out
}
fn ids(row: &Value) -> Vec<usize> {
    rows(&row["ids"])
        .iter()
        .filter_map(|v| v.as_u64().and_then(|i| i.try_into().ok()))
        .collect()
}
fn letter(v: &Value) -> bool {
    matches!(text(v), "A" | "B" | "C" | "D")
}
fn annotated(r: &Value) -> bool {
    truthy(&r["ids"])
        && matches!(text(&r["mark"]), "对" | "错")
        && !truthy(&r["paired_mark_verified"])
        && !letter(&r["correction"])
}
fn stem_letters(v: &Value, all: &[(i32, Pos)]) -> Vec<(i32, Pos)> {
    all.iter()
        .copied()
        .filter(|&(n, p)| {
            let r = at(v, p);
            r["mark"] == "错"
                && !truthy(&r["paired_mark_verified"])
                && rows(&r["ids"]).len() == 1
                && letter(&r["correction"])
                && all
                    .iter()
                    .any(|&(k, other)| p.0 == other.0 && (n - k).abs() == 1)
        })
        .collect()
}
fn independent_ticks(v: &Value) -> BTreeMap<(String, usize), String> {
    let looks = rows(&v["looks"]);
    if looks.len() != 4 {
        return BTreeMap::new();
    }
    let mut choices: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut seen: BTreeMap<usize, BTreeSet<(String, String)>> = BTreeMap::new();
    for (i, look) in looks.iter().enumerate() {
        for row in rows(&look["materials"])
            .iter()
            .flat_map(|g| rows(&g["items"]))
        {
            let n = number(row);
            if i < 2 {
                choices
                    .entry(n)
                    .or_default()
                    .insert(text(&row["student"]).into());
            } else {
                for id in ids(row) {
                    seen.entry(id)
                        .or_default()
                        .insert((n.clone(), text(&row["red"]).into()));
                }
            }
        }
    }
    let mut out = BTreeMap::new();
    for (id, views) in seen {
        if views.len() != 1 {
            continue;
        }
        let (n, symbol) = views.into_iter().next().unwrap();
        let Some(c) = choices.get(&n).filter(|c| c.len() == 1) else {
            continue;
        };
        let l = c.first().unwrap();
        if symbol == "勾" && matches!(l.as_str(), "A" | "B" | "C" | "D") {
            out.insert((n, id), l.clone());
        }
    }
    out
}
pub fn needs_saved_check(v: &Value) -> bool {
    if v["mark_geometry_checked"] == 3 || !truthy(&v["red_marks"]) {
        return false;
    }
    let all = reading_rows(v);
    all.iter().any(|(_, p)| {
        let r = at(v, *p);
        truthy(&r["ids"])
            && ((v["mark_geometry_checked"] != 2
                && (!truthy(&v["mark_geometry_checked"])
                    || rows(&r["ids"]).len() >= 2 && !truthy(&r["correction"])))
                || annotated(r))
    }) || !stem_letters(v, &all).is_empty()
        || !independent_ticks(v).is_empty()
}
fn annotations(
    boxes: &[BoxRect],
    shapes: &[Shape],
    readings: &[Row],
    anchors: &BTreeMap<i32, BoxRect>,
) -> (BTreeSet<usize>, BTreeSet<usize>) {
    let mut scores = BTreeSet::new();
    let mut words = BTreeSet::new();
    let mut prose = false;
    let top = anchors.values().map(|b| b[1]).min().unwrap_or(0);
    for (&[x, y, r, b], t, _) in readings.iter().map(|(b, t, s)| (b, t, s)) {
        let score = SCORE.is_match(t);
        let option = OPTION_LABEL.is_match(t.trim_start());
        for (i, &[ax, ay, ar, ab]) in boxes.iter().enumerate() {
            if score && x <= ax && y <= ay && ar <= r && ab <= b {
                scores.insert(i + 1);
            }
            if shapes[i] != Shape::Patch
                || 2 * x > ax + ar
                || ax + ar >= 2 * r
                || 2 * y > ay + ab
                || ay + ab >= 2 * b
            {
                continue;
            }
            if option && ax > x && ax + ar > 2 * (x + b - y) {
                words.insert(i + 1);
            } else if b < top && t.split_whitespace().count() >= 4 {
                prose = true;
            }
        }
    }
    if !prose {
        words.clear();
    }
    (scores, words)
}
fn move_letters(
    v: &mut Value,
    letters: &[(i32, Pos)],
    unique: &BTreeMap<i32, Pos>,
    anchors: &BTreeMap<i32, BoxRect>,
    readings: &[Row],
    mask: &GrayImage,
    boxes: &[BoxRect],
) -> Vec<String> {
    let options = readings
        .iter()
        .filter(|(_, t, _)| OPTION.is_match(t.trim_start()))
        .map(|(b, _, _)| b)
        .collect::<Vec<_>>();
    let mut warnings = Vec::new();
    for &(n, p) in letters {
        let Some(loc) = anchors.get(&n).filter(|_| unique.get(&n) == Some(&p)) else {
            continue;
        };
        let source = at(v, p);
        let ids = ids(source);
        let [id] = ids.as_slice() else { continue };
        let Some(b) = id.checked_sub(1).and_then(|i| boxes.get(i)) else {
            continue;
        };
        if rows(&v["materials"]).iter().enumerate().any(|(g, m)| {
            rows(&m["items"])
                .iter()
                .enumerate()
                .any(|(i, r)| (g, i) != p && rows(&r["ids"]).contains(&json!(id)))
        }) {
            continue;
        }
        let Some([l, t, r, b]) = pixels::extent(mask, *b) else {
            continue;
        };
        let (cx, cy) = (l + r, t + b);
        let owners = anchors
            .iter()
            .filter(|(_, a)| a[0] <= l && a[1] <= t && r <= a[2] && b <= a[3])
            .collect::<Vec<_>>();
        let [(&owner, dest)] = owners[..] else {
            continue;
        };
        if (n - owner).abs() != 1
            || options
                .iter()
                .any(|a| 2 * a[0] <= cx && cx <= 2 * a[2] && 2 * a[1] <= cy && cy <= 2 * a[3])
        {
            continue;
        }
        let Some(&target) = unique.get(&owner).filter(|q| q.0 == p.0) else {
            continue;
        };
        let tr = at(v, target);
        if truthy(&tr["ids"])
            || truthy(&tr["correction"])
            || truthy(&tr["paired_mark_verified"])
            || !matches!(text(&tr["mark"]), "未批改" | "未作答" | "看不清")
            || loc[0].max(dest[0]) >= loc[2].min(dest[2])
            || 2 * loc[1] <= cy && cy <= 2 * loc[3]
        {
            continue;
        }
        let l = text(&source["correction"]).to_string();
        extend(
            at_mut(v, p),
            &json!({"mark":"看不清","correction":"","ids":[],"paired_mark_verified":false,"evidence":format!("原判所用红笔在第{owner}题题干内，这一题的对错待核。")}),
        );
        let to = at_mut(v, target);
        if text(&to["student"]).is_empty() || to["student"] == l {
            extend(to, &json!({"student":"?","original_uncertain":true}));
        }
        extend(
            to,
            &json!({"mark":"错","correction":l,"ids":[id],"paired_mark_verified":false,"evidence":format!("印刷第{owner}题题干行内另写红笔 {l}。")}),
        );
        remove(to, "correction_unclear");
        warnings.push(format!(
            "原图的红笔 {l} 在第{owner}题题干内，已从第{n}题移回第{owner}题。"
        ));
    }
    warnings
}
pub fn verify(
    ocr: &mut PageOcr,
    v: &mut Value,
    image: &RgbImage,
    mask: &GrayImage,
    colour: &str,
    boxes: &[BoxRect],
) -> PhotoResult<()> {
    let all = reading_rows(v);
    if boxes.is_empty()
        || colour != "红"
        || v["red_marks"] != boxes.len()
        || !all.iter().any(|(_, p)| truthy(&at(v, *p)["ids"]))
    {
        return Ok(());
    }
    let shapes = boxes.iter().map(|b| shape(mask, *b)).collect::<Vec<_>>();
    let unique: BTreeMap<_, _> = all
        .iter()
        .copied()
        .filter(|(n, _)| all.iter().filter(|(k, _)| k == n).count() == 1)
        .collect();
    let letters = stem_letters(v, &all);
    let independent = independent_ticks(v);
    let notes = all
        .iter()
        .filter(|(_, p)| annotated(at(v, *p)))
        .map(|(_, p)| *p)
        .collect::<HashSet<_>>();
    if letters.is_empty()
        && independent.is_empty()
        && notes.is_empty()
        && !shapes
            .iter()
            .any(|s| matches!(s, Shape::Tick(_, _) | Shape::Patch))
        && !unique
            .values()
            .any(|p| rows(&at(v, *p)["ids"]).len() >= 2 && !truthy(&at(v, *p)["correction"]))
    {
        return Ok(());
    }
    let readings = ocr.rows(image, true, false)?;
    let (w, h) = (f64::from(image.width()), f64::from(image.height()));
    let anchors = locations(&readings, image.width(), &unique.keys().copied().collect());
    let mut ticks: BTreeMap<i32, Vec<usize>> = BTreeMap::new();
    for (&n, loc) in &anchors {
        let center = f64::from(loc[1] + loc[3]) / 2.;
        let x = f64::from(loc[0]);
        let below = anchors
            .iter()
            .filter(|(k, b)| {
                **k > n && f64::from(b[1]) > center && f64::from((b[0] - loc[0]).abs()) <= 0.07 * w
            })
            .map(|(_, b)| f64::from(b[1]))
            .reduce(f64::min)
            .unwrap_or(center + 0.15 * h);
        for (i, s) in shapes.iter().enumerate() {
            if let Shape::Tick(bx, by) = *s {
                if x - 0.13 * w <= bx
                    && bx <= x + 0.035 * w
                    && center - 0.015 * h <= by
                    && by < below.min(center + 0.095 * h)
                {
                    ticks.entry(n).or_default().push(i + 1);
                }
            }
        }
    }
    let mut warnings = move_letters(v, &letters, &unique, &anchors, &readings, mask, boxes);
    let (scores, highlights) = if notes.is_empty() {
        Default::default()
    } else {
        annotations(boxes, &shapes, &readings, &anchors)
    };
    for &(n, p) in &all {
        if unique.get(&n) != Some(&p) {
            continue;
        }
        let source = at(v, p).clone();
        let id = ids(&source);
        let mark = text(&source["mark"]);
        let student = text(&source["student"]);
        let gets = |k: &usize| {
            k.checked_sub(1)
                .and_then(|i| shapes.get(i))
                .copied()
                .unwrap_or(Shape::Other)
        };
        let shared: BTreeSet<_> = all
            .iter()
            .filter(|(_, other)| *other != p)
            .flat_map(|(_, other)| ids(at(v, *other)))
            .collect();
        let item = at_mut(v, p);
        let loc = anchors.get(&n);
        if notes.contains(&p) && !id.is_empty() {
            let score = id.iter().all(|k| scores.contains(k));
            if score
                || id.iter().all(|k| highlights.contains(k))
                    && matches!(student, "" | "?")
                    && !truthy(&item["correction"])
            {
                let d = if score {
                    "加分数字"
                } else {
                    "印刷单词上的荧光标记"
                };
                extend(
                    item,
                    &json!({"mark":"看不清","correction":"","ids":[],"evidence":format!("原判所用色块是{d}，本题对错待核。")}),
                );
                warnings.push(format!("第{n}题的{d}曾被当成批改，已撤销这项判定。"));
                continue;
            }
        }
        if let Some(&a) = loc {
            let below = anchors
                .values()
                .filter(|b| b[1] > a[3] && f64::from((b[0] - a[0]).abs()) < w * 0.07)
                .map(|b| b[1])
                .min()
                .unwrap_or(h as i32);
            if mark == "对"
                && !truthy(&source["paired_mark_verified"])
                && letter(&source["student"])
                && id.len() == 1
                && independent
                    .get(&(n.to_string(), id[0]))
                    .is_some_and(|l| l == student)
            {
                if let Some(chosen) = pixels::option_at(&readings, mask, boxes, &id, a, below, true)
                    .filter(|l| l != student)
                    && pixels::option_at(&readings, mask, boxes, &id, a, below, false).as_ref()
                        == Some(&chosen)
                {
                    extend(
                        item,
                        &json!({"mark":"错","correction":chosen,"paired_mark_verified":true,"evidence":format!("分色后读到学生选 {student}，红勾落在本题印刷 {chosen} 选项上。")}),
                    );
                    warnings.push(format!(
                        "第{n}题的红勾指向 {chosen} 选项，已核对学生原选 {student}。"
                    ));
                    continue;
                }
            }
            if id.len() >= 2
                && !truthy(&source["correction"])
                && matches!(mark, "对" | "错" | "看不清")
                && !truthy(&source["original_uncertain"])
            {
                let unshared = id
                    .iter()
                    .copied()
                    .filter(|i| !shared.contains(i))
                    .collect::<Vec<_>>();
                if let Some((orig, c)) =
                    pixels::crossed_choice(ocr, image, mask, boxes, &unshared, a, below)?
                        .filter(|(o, _)| matches!(student, "" | "?") || student == o)
                {
                    extend(
                        item,
                        &json!({"student":orig,"mark":"错","correction":c,"paired_mark_verified":true,"evidence":format!("题号旁的 {orig} 被红笔划掉，旁边另写红笔 {c}")}),
                    );
                    warnings.push(format!("第{n}题已按题号和两种笔迹核实原选及订正"));
                    continue;
                }
            }
            if mark == "对"
                && letter(&source["student"])
                && !id.is_empty()
                && id.iter().all(|k| matches!(gets(k), Shape::Tick(_, _)))
            {
                let below = anchors
                    .iter()
                    .filter(|(k, b)| **k > n && b[1] > a[3])
                    .map(|(_, b)| b[1])
                    .min()
                    .unwrap_or(h as i32);
                if let Some(chosen) =
                    pixels::option_at(&readings, mask, boxes, &id, a, below, false)
                        .filter(|l| l != student)
                {
                    if let Some([x, y]) = pixels::margin_cross(mask, a)? {
                        let mut both: BTreeSet<_> = id.iter().copied().collect();
                        both.extend(
                            boxes
                                .iter()
                                .enumerate()
                                .filter(|(_, b)| b[0] <= x && x < b[2] && b[1] <= y && y < b[3])
                                .map(|(i, _)| i + 1),
                        );
                        extend(
                            item,
                            &json!({"mark":"错","correction":chosen,"paired_mark_verified":true,"ids":both,"evidence":format!("题号旁有红叉，另在本题印刷{chosen}项处打勾")}),
                        );
                        warnings.push(format!(
                            "第{n}题选项旁的勾原被当成整题正确；已核对学生作答和题旁红叉"
                        ));
                    } else {
                        extend(
                            item,
                            &json!({"mark":"看不清","correction":"","evidence":format!("红勾落在{chosen}项，与读到的学生选项不一致")}),
                        );
                        warnings.push(format!("第{n}题红勾位于其他选项，本题对错待核"));
                    }
                    continue;
                }
            }
        }
        if matches!(mark, "错" | "对")
            && !id.is_empty()
            && id.iter().all(|k| gets(k) == Shape::Patch)
            && let Some(a) = loc.or_else(|| anchors.get(&(n + 1)))
            && id
                .iter()
                .all(|k| f64::from(boxes[k - 1][3]) < (0.14 * h).min(f64::from(a[1]) - 0.22 * h))
        {
            extend(
                item,
                &json!({"mark":"看不清","correction":"","ids":[],"student":"?","evidence":"原编号色块位于试卷上沿，题旁批改与作答未核实"}),
            );
            warnings.push(format!("第{n}题原判记号是照片上沿色块，已撤销判定"));
            continue;
        }
        let Some(local) = ticks.get(&n).filter(|v| v.len() == 1) else {
            continue;
        };
        if truthy(&source["correction"])
            || ![n - 1, n + 1]
                .iter()
                .any(|k| ticks.get(k).is_some_and(|v| v.len() == 1))
        {
            continue;
        }
        if mark == "错" {
            if id.is_empty()
                || !id.iter().all(|k| {
                    gets(k) == Shape::Stroke
                        && f64::from(boxes[k - 1][0]) > f64::from(anchors[&n][0]) + 0.06 * w
                })
            {
                continue;
            }
            warnings.push(format!(
                "第{n}题原判叉来自远处单斜线，本题题号旁有与邻题同式的红勾"
            ));
        }
        if mark != "对" {
            extend(
                item,
                &json!({"mark":"对","correction":"","ids":local,"evidence":"题号旁的红勾与邻题同式，已按原图位置核对"}),
            );
        }
    }
    if !warnings.is_empty() {
        let mut existing = rows(&v["mark_warnings"]).to_vec();
        for w in warnings {
            if !existing.contains(&json!(w)) {
                existing.push(w.into());
            }
        }
        v["mark_warnings"] = existing.into();
    }
    Ok(())
}
