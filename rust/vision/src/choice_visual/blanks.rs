use super::*;
use crate::paper;
use std::{collections::VecDeque, sync::Mutex, time::SystemTime};

unsafe extern "C" {
    fn aa_choice_rules(rgb: *const u8, w: i32, h: i32, boxes: *mut i32, capacity: i32) -> i32;
}
static ALREADY: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?i)_{2,}|\bGAP\b").unwrap());
type Key = (PathBuf, u64, SystemTime, bool);
type Stems = BTreeMap<u32, String>;
static CACHE: LazyLock<Mutex<VecDeque<(Key, Stems)>>> = LazyLock::new(Mutex::default);
// Pillow's default 'GAP' ink rendered at each possible size for a 2200px page.
// The atlas stores only these three letters, their measured width and baseline.
const LABELS: &[u8] = include_bytes!("gap-labels.bin");
fn label(size: i32) -> (i32, &'static [u8]) {
    let mut p = LABELS;
    while !p.is_empty() {
        let w = i32::from(p[0]);
        let h = i32::from(p[1]);
        let n = ((w + 2) * (h + 1)) as usize;
        if size == h {
            return (w, &p[2..2 + n]);
        }
        p = &p[2 + n..];
    }
    unreachable!()
}
fn marked(ocr: &mut PageOcr, path: &Path, clear: bool) -> PhotoResult<Stems> {
    let meta = path.metadata()?;
    let k = (path.to_owned(), meta.len(), meta.modified()?, clear);
    if let Ok(mut cache) = CACHE.lock()
        && let Some(i) = cache.iter().position(|v| v.0 == k)
    {
        let hit = cache.remove(i).unwrap();
        let out = hit.1.clone();
        cache.push_back(hit);
        return Ok(out);
    }
    let source = upright(ocr, path)?;
    let mut page = photos::thumbnail(&source, 2200);
    let w = page.width() as i32;
    let h = page.height() as i32;
    let n = unsafe { aa_choice_rules(page.as_ptr(), w, h, std::ptr::null_mut(), 0) };
    if n < 0 {
        return Err("无法提取印刷横线".into());
    }
    let mut rules = vec![0; (n * 4) as usize];
    if n > 0 && unsafe { aa_choice_rules(page.as_ptr(), w, h, rules.as_mut_ptr(), n) } != n {
        return Err("印刷横线检测失败".into());
    }
    let ink = page
        .pixels()
        .map(|p| {
            (19595 * u32::from(p[0]) + 38470 * u32::from(p[1]) + 7471 * u32::from(p[2]) + 32768)
                >> 16
                < 150
        })
        .collect::<Vec<_>>();
    let mut found = false;
    for rule in rules.chunks_exact(4) {
        let x = rule[0];
        let y = rule[1];
        let width = rule[2];
        let height = rule[3];
        let size = 12.max((w / 58).min((f64::from(width) * 0.38) as i32));
        let (len, bitmap) = label(size);
        let top = y - size;
        if len + 2 > width || top < 0 {
            continue;
        }
        let area = (y - 2 - top) * (width - 4);
        let dark = (top..y - 2)
            .map(|i| {
                (x + 2..x + width - 2)
                    .filter(|j| ink[(i * w + j) as usize])
                    .count()
            })
            .sum::<usize>();
        if (dark as f64) > f64::from(area) * 0.035 {
            continue;
        }
        found = true;
        let first = if clear { y } else { top };
        let last = (y + height - i32::from(clear)).min(h - 1);
        for yy in first..=last {
            for xx in x..x + width {
                page.put_pixel(xx as u32, yy as u32, image::Rgb([255; 3]));
            }
        }
        if !clear {
            let left = x + (width - len) / 2;
            for yy in 0..=size {
                for xx in 0..len + 2 {
                    let shade = bitmap[(yy * (len + 2) + xx) as usize];
                    if shade != 0 && left + xx < w {
                        page.put_pixel(
                            (left + xx) as u32,
                            (top + yy) as u32,
                            image::Rgb([255 - shade; 3]),
                        );
                    }
                }
            }
        }
    }
    let result = if found {
        stems(&paper::photo_text(ocr, &page, 2200)?)
    } else {
        BTreeMap::new()
    };
    if let Ok(mut cache) = CACHE.lock() {
        cache.push_back((k, result.clone()));
        if cache.len() > 24 {
            cache.pop_front();
        }
    }
    Ok(result)
}
pub fn read(
    ocr: &mut PageOcr,
    photo: &Value,
    requested: &BTreeSet<u32>,
) -> PhotoResult<Vec<String>> {
    let original = stems(text(&photo["text"]));
    let wanted = requested
        .iter()
        .filter(|n| {
            original
                .get(*n)
                .is_some_and(|t| !t.is_empty() && !ALREADY.is_match(t))
        })
        .collect::<Vec<_>>();
    if wanted.is_empty() {
        return Ok(vec![]);
    }
    let path = Path::new(text(&photo["image_path"]));
    let marked = marked(ocr, path, false)?;
    let mut result = vec![];
    for &n in wanted {
        let Some(stem) = marked.get(&n) else { continue };
        if stem.matches("GAP").count() != 1 {
            continue;
        }
        let (l, r) = stem.split_once("GAP").unwrap();
        let expected = key(&format!("{l}{r}"));
        let actual = key(&original[&n]);
        if actual != expected {
            let pos = key(l).len();
            if actual.len() != expected.len() + 1
                || pos >= actual.len()
                || format!("{}{}", &actual[..pos], &actual[pos + 1..]) != expected
            {
                continue;
            }
            let cleared = self::marked(ocr, path, true)?;
            if key(cleared.get(&n).map(String::as_str).unwrap_or("")) != expected {
                continue;
            }
        }
        result.push(format!(
            "图{}第{n}题 {}",
            photo["image_number"],
            stem.replace("GAP", " ____ ").trim()
        ))
    }
    Ok(result)
}
