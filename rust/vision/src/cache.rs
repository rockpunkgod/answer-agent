use crate::photos::{aspect, distance, load, signature};
use chrono::{DateTime, Datelike, Local, TimeDelta};
use image::RgbImage;
use std::cmp::Ordering;
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::SystemTime;

const SMALL_EDGE: u32 = 1000;

pub fn cache_dirs(root: &Path, now: DateTime<Local>, hours: i64) -> Vec<PathBuf> {
    let last = now.format("%Y-%m").to_string();
    let previous = if now.month() == 1 {
        format!("{:04}-12", now.year() - 1)
    } else {
        format!("{:04}-{:02}", now.year(), now.month() - 1)
    };
    let first = (now - TimeDelta::hours(hours))
        .format("%Y-%m")
        .to_string()
        .min(previous);
    let mut result = Vec::new();
    let Ok(accounts) = fs::read_dir(root) else {
        return result;
    };
    for account in accounts.flatten() {
        let Ok(dirs) = fs::read_dir(account.path().join("Cache").join("Image")) else {
            continue;
        };
        for d in dirs.flatten() {
            let name = d.file_name().to_string_lossy().into_owned();
            if name >= first && name <= last && d.path().is_dir() {
                result.push(d.path());
            }
        }
    }
    result
}

#[derive(Clone)]
struct Sample {
    coarse: Vec<f32>,
    ratio: f64,
    edge: u32,
}

#[derive(Clone)]
struct Match {
    path: PathBuf,
    distance: f64,
    edge: u32,
    size: u64,
    stamp: SystemTime,
}

fn quality_order(a: &Match, b: &Match) -> Ordering {
    (a.edge, a.size)
        .cmp(&(b.edge, b.size))
        .then_with(|| b.distance.total_cmp(&a.distance))
}

fn family(path: &Path) -> String {
    path.file_stem()
        .unwrap_or_default()
        .to_string_lossy()
        .split('(')
        .next()
        .unwrap_or_default()
        .into()
}

fn sharper(thumb: &RgbImage, best: &Match, matches: &[Match], nearest: f64) -> Option<Match> {
    if best.edge >= SMALL_EDGE || nearest > 0.12 {
        return None;
    }
    let observed = load(&best.path).ok()?;
    let target = signature(thumb, (80, 80));
    let preview = signature(&observed, (80, 80));
    if distance(&target, &preview) > 0.16 {
        return None;
    }
    let ratio = aspect(thumb);
    let mut families: Vec<(String, f32, &Match)> = Vec::new();
    for candidate in matches {
        if candidate.edge < SMALL_EDGE
            || candidate.distance > 0.30_f64.min(nearest + 0.25)
            || candidate.path.parent() != best.path.parent()
        {
            continue;
        }
        let dt = candidate
            .stamp
            .duration_since(best.stamp)
            .or_else(|_| best.stamp.duration_since(candidate.stamp))
            .ok()?;
        if dt.as_secs_f64() > 300.0 {
            continue;
        }
        let Ok(photo) = load(&candidate.path) else {
            continue;
        };
        if (aspect(&photo) - ratio).abs() > 0.02 * ratio {
            continue;
        }
        let fine = signature(&photo, (80, 80));
        let err = distance(&fine, &target).max(distance(&fine, &preview));
        if err > 0.30 {
            continue;
        }
        let name = family(&candidate.path);
        if let Some(slot) = families.iter_mut().find(|(n, _, _)| n == &name) {
            if (candidate.edge, candidate.size) > (slot.2.edge, slot.2.size)
                || ((candidate.edge, candidate.size) == (slot.2.edge, slot.2.size) && err < slot.1)
            {
                *slot = (name, err, candidate);
            }
        } else {
            families.push((name, err, candidate));
        }
    }
    families.sort_by(|a, b| a.1.total_cmp(&b.1));
    if families.len() > 1 && (f64::from(families[1].1) - f64::from(families[0].1)) < 0.04 {
        return None;
    }
    families.first().map(|(_, _, m)| (*m).clone())
}

#[derive(Default)]
pub struct OriginalMatcher {
    signatures: Mutex<HashMap<(PathBuf, SystemTime), Option<Arc<Sample>>>>,
}

impl OriginalMatcher {
    fn sample(&self, path: &Path, stamp: SystemTime) -> Option<Arc<Sample>> {
        let key = (path.to_owned(), stamp);
        if let Some(sample) = self
            .signatures
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .get(&key)
        {
            return sample.clone();
        }
        let sample = load(path).ok().map(|image| {
            Arc::new(Sample {
                coarse: signature(&image, (24, 32)),
                ratio: aspect(&image),
                edge: image.width().max(image.height()),
            })
        });
        self.signatures
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(key, sample.clone());
        sample
    }

    pub fn find_original(
        &self,
        thumb: &RgbImage,
        root: &Path,
        now: DateTime<Local>,
        hours: i64,
    ) -> Option<PathBuf> {
        let target = signature(thumb, (24, 32));
        let ratio = aspect(thumb);
        let cutoff: SystemTime = (now - TimeDelta::hours(hours)).into();
        let mut matches = Vec::new();
        for dir in cache_dirs(root, now, hours) {
            let Ok(files) = fs::read_dir(dir) else {
                continue;
            };
            for f in files.flatten() {
                let path = f.path();
                let Ok(meta) = fs::metadata(&path) else {
                    continue;
                };
                let Ok(stamp) = meta.modified() else { continue };
                if !meta.is_file() || stamp < cutoff || meta.len() <= 2000 {
                    continue;
                }
                let Some(sample) = self.sample(&path, stamp) else {
                    continue;
                };
                if (sample.ratio - ratio).abs() <= 0.08 * ratio {
                    matches.push(Match {
                        path,
                        distance: f64::from(distance(&target, &sample.coarse)),
                        edge: sample.edge,
                        size: meta.len(),
                        stamp,
                    });
                }
            }
        }
        let nearest = matches.iter().map(|m| m.distance).min_by(f64::total_cmp)?;
        if nearest > 0.45 {
            return None;
        }
        let best = matches
            .iter()
            .filter(|m| m.distance <= nearest + 0.12)
            .reduce(|a, b| if quality_order(b, a).is_gt() { b } else { a })?;
        let mut best = sharper(thumb, best, &matches, nearest).unwrap_or_else(|| best.clone());
        let stem = family(&best.path);
        if let Some(siblings) = best.path.parent().and_then(|p| fs::read_dir(p).ok()) {
            for sibling in siblings.flatten() {
                let path = sibling.path();
                if path == best.path || family(&path) != stem {
                    continue;
                }
                let Ok(meta) = fs::metadata(&path) else {
                    continue;
                };
                let Ok(photo) = load(&path) else { continue };
                let edge = photo.width().max(photo.height());
                if (edge, meta.len()) > (best.edge, best.size)
                    && (aspect(&photo) - ratio).abs() <= 0.08 * ratio
                    && f64::from(distance(&signature(&photo, (24, 32)), &target))
                        <= (nearest + 0.12).min(0.45)
                {
                    best.path = path;
                    best.edge = edge;
                    best.size = meta.len();
                }
            }
        }
        Some(best.path)
    }

    pub fn matches_cached_photo(
        &self,
        thumb: &RgbImage,
        root: &Path,
        now: DateTime<Local>,
        hours: i64,
    ) -> bool {
        let Some(path) = self.find_original(thumb, root, now, hours) else {
            return false;
        };
        let Ok(original) = load(&path) else {
            return false;
        };
        (aspect(&original) / aspect(thumb) - 1.0).abs() <= 0.08
            && distance(&signature(&original, (80, 80)), &signature(thumb, (80, 80))) <= 0.30
    }
}
