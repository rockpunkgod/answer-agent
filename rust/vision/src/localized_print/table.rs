use super::*;

static NUMBER: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^\s*(\d{1,3})[.．、)]\s*A\s*[.．、)]\s*([A-Za-z].*)$").unwrap());
static OPTION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^\s*([BCD])(?:\s*[.．、)/]\s*|\s+|\b)([A-Za-z].*)$|^\s*([BCD])([a-z][a-z ].*)$")
        .unwrap()
});
static WORDS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[A-Za-z]+(?:[-’'][A-Za-z]+)*(?: [A-Za-z]+(?:[-’'][A-Za-z]+)*){0,5}$").unwrap()
});

fn numbered(text: &str) -> Option<(u32, &str)> {
    let c = NUMBER.captures(text)?;
    Some((c[1].parse().ok()?, c.get(2)?.as_str()))
}
fn option(text: &str) -> Option<(char, &str)> {
    let c = OPTION.captures(text)?;
    Some((
        c.get(1).or_else(|| c.get(3))?.as_str().chars().next()?,
        c.get(2).or_else(|| c.get(4))?.as_str(),
    ))
}
fn mid(b: &[i32; 4]) -> f64 {
    f64::from(b[1] + b[3]) / 2.
}
fn median(mut v: Vec<f64>) -> f64 {
    v.sort_by(f64::total_cmp);
    v[v.len() / 2]
}

pub fn options(
    ocr: &mut PageOcr,
    image: &RgbImage,
    rows: &[Row],
    wanted: &BTreeSet<u32>,
) -> PhotoResult<BTreeMap<u32, [String; 4]>> {
    let mut labels: Vec<_> = rows
        .iter()
        .filter_map(|r| numbered(&r.1).map(|(n, w)| (n, r, w)))
        .collect();
    labels.sort_by(|a, b| mid(&a.1.0).total_cmp(&mid(&b.1.0)));
    if labels.len() < 8
        || labels
            .windows(2)
            .any(|pair| pair[0].0 >= pair[1].0 || pair[1].0 - pair[0].0 > 2)
    {
        return Ok(BTreeMap::new());
    }
    let step = median(
        labels
            .windows(2)
            .map(|w| (mid(&w[1].1.0) - mid(&w[0].1.0)) / f64::from(w[1].0 - w[0].0))
            .collect(),
    );
    if step < 6.
        || labels.windows(2).any(|w| {
            ((mid(&w[1].1.0) - mid(&w[0].1.0)) / f64::from(w[1].0 - w[0].0) - step).abs()
                > step * 0.28
        })
    {
        return Ok(BTreeMap::new());
    }
    let first = mid(&labels[0].1.0);
    let last = mid(&labels.last().unwrap().1.0);
    let mut columns: Vec<(f64, f64, Vec<(&Row, &str)>)> = Vec::new();
    for letter in ['B', 'C', 'D'] {
        let prev_x = columns
            .last()
            .map_or(labels[0].1.0[0] as f64, |(x, _, _)| *x);
        let candidates: Vec<_> = rows
            .iter()
            .filter_map(|r| {
                option(&r.1)
                    .filter(|(l, _)| *l == letter)
                    .map(|(_, w)| (r, w))
            })
            .filter(|(r, _)| {
                (r.0[0] as f64) > prev_x + step * 2.
                    && mid(&r.0) >= first - step * 0.55
                    && mid(&r.0) <= last + step * 1.1
            })
            .collect();
        if candidates.len() < 6 {
            return Ok(BTreeMap::new());
        }
        let x = median(candidates.iter().map(|(r, _)| f64::from(r.0[0])).collect());
        let candidates: Vec<_> = candidates
            .into_iter()
            .filter(|(r, _)| (f64::from(r.0[0]) - x).abs() < step * 1.6)
            .collect();
        let ax = f64::from(labels[0].1.0[0]);
        let offset = if let Some((bx, offset, _)) = columns.first() {
            offset * (x - ax) / (bx - ax)
        } else {
            let Some(initial) = candidates
                .iter()
                .map(|(r, _)| mid(&r.0))
                .min_by(f64::total_cmp)
            else {
                return Ok(BTreeMap::new());
            };
            if (initial - first).abs() > step * 0.52 {
                return Ok(BTreeMap::new());
            }
            initial - first
        };
        let mut offsets = Vec::new();
        for (_, a, _) in &labels {
            if let Some(delta) = candidates
                .iter()
                .map(|(r, _)| mid(&r.0) - mid(&a.0))
                .min_by(|x, y| (x - offset).abs().total_cmp(&(y - offset).abs()))
                .filter(|d| (d - offset).abs() < step * 0.30)
            {
                offsets.push(delta);
            }
        }
        if offsets.len() * 4 < labels.len() * 3 {
            return Ok(BTreeMap::new());
        }
        columns.push((x, median(offsets), candidates));
    }
    let mut result = BTreeMap::new();
    for (number, a, first_word) in labels.into_iter().filter(|(n, _, _)| wanted.contains(n)) {
        let mut cells = vec![(a, first_word)];
        for (_, offset, column) in &columns {
            let mut candidates = column
                .iter()
                .filter(|(b, _)| (mid(&b.0) - mid(&a.0) - offset).abs() < step * 0.30);
            if let Some(&cell) = candidates.next()
                && candidates.next().is_none()
            {
                cells.push(cell);
            }
        }
        if cells.len() != 4 {
            continue;
        }
        let slope = (mid(&cells[3].0.0) - mid(&a.0)) / f64::from(cells[3].0.0[0] - a.0[0]);
        let mut values = Vec::new();
        for (index, (cell, original)) in cells.into_iter().enumerate() {
            let [x, y, right, bottom] = cell.0;
            let patch = crop(
                image,
                [
                    (x - 4).max(0),
                    (y - 3).max(0),
                    (right + 5).min(image.width() as i32),
                    (bottom + 3).min(image.height() as i32),
                ],
            );
            let straight = RgbImage::from_fn(patch.width(), patch.height(), |px, py| {
                let at = py as i32 + (f64::from(px) * slope).round() as i32;
                if !(0..patch.height() as i32).contains(&at) {
                    return Rgb([255; 3]);
                }
                let level = ink::grayscale(patch.get_pixel(px, at as u32));
                let contrasted = if level > 150 {
                    255
                } else {
                    level.saturating_mul(2).saturating_sub(80)
                };
                Rgb([contrasted; 3])
            });
            let refocused = ocr.isolated_text(straight)?;
            let safe = refocused
                .as_deref()
                .and_then(|v| {
                    if index == 0 {
                        numbered(v).filter(|(n, _)| *n == number).map(|(_, w)| w)
                    } else {
                        option(v)
                            .filter(|(l, _)| *l == ['A', 'B', 'C', 'D'][index])
                            .map(|(_, w)| w)
                    }
                })
                .filter(|w| WORDS.is_match(w));
            let normalize = |s: &str| s.split_whitespace().collect::<Vec<_>>().join(" ");
            let word = normalize(original);
            if !WORDS.is_match(&word)
                || safe.is_some_and(|again| !normalize(again).eq_ignore_ascii_case(&word))
            {
                break;
            }
            values.push(word);
        }
        if let Ok(values) = values.try_into() {
            result.insert(number, values);
        }
    }
    Ok(result)
}
