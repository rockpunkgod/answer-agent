//! Offline forwarded-material replay with a disposable DB, retained attachments and stored OCR.
#[cfg(all(windows, feature = "native-ocr"))]
fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    use answer_autopilot::cursor::{
        chat::Row,
        delivery, record_cards,
        records::{
            self,
            intake::{self, Card, RecordMaterial},
            pages::{self, Page},
            window::{self, RecordWindow, ScrollPosition},
        },
    };
    use answer_vision::photos;
    use image::RgbImage;
    use rusqlite::Connection;
    use serde_json::{Value, json};
    use sha2::{Digest, Sha256};
    use std::{
        io::{self, BufRead, Write},
        path::{Path, PathBuf},
        time::Duration,
    };
    fn image(v: &Value) -> Result<RgbImage, Box<dyn std::error::Error + Send + Sync>> {
        photos::load(Path::new(v.as_str().ok_or("image file")?))
    }
    fn describe(e: &records::Entry) -> Value {
        json!({"sender":e.sender,"when":e.when,"text":e.text,"kind":if e.crop.is_some(){"image"}else{"text"},
        "top":e.top,"bottom":e.bottom,"sha":e.crop.as_ref().map(|im|format!("{:x}",Sha256::digest(im.as_raw())))})
    }
    struct Feed {
        shots: Vec<(RgbImage, Vec<Row>)>,
        n: usize,
        ms: u64,
        scroll: Vec<i32>,
        positions: Vec<Option<ScrollPosition>>,
        fail: bool,
    }
    impl RecordWindow for Feed {
        fn alive(&mut self) -> bool {
            true
        }
        fn heartbeat(&mut self) {}
        fn elapsed(&self) -> Duration {
            Duration::from_millis(self.ms)
        }
        fn wait(&mut self, ms: u64) {
            self.ms += ms
        }
        fn capture(&mut self) -> delivery::Result<(RgbImage, Vec<Row>)> {
            let s = self.shots[self.n.min(self.shots.len() - 1)].clone();
            self.n += 1;
            Ok(s)
        }
        fn position(&mut self) -> Option<ScrollPosition> {
            self.positions
                .get(self.n.saturating_sub(1))
                .copied()
                .flatten()
        }
        fn scroll(&mut self, _: (f64, f64), n: i32) -> delivery::Result<bool> {
            self.scroll.push(n);
            Ok(!self.fail)
        }
    }
    struct Material {
        items: Vec<(PathBuf, String)>,
        idx: usize,
        files: Vec<(i64, String)>,
    }
    impl RecordMaterial for Material {
        fn image(
            &mut self,
            _: &Connection,
            _: &str,
            _: &RgbImage,
        ) -> delivery::Result<(PathBuf, String)> {
            let r = self.items[self.idx % self.items.len()].clone();
            self.idx += 1;
            Ok(r)
        }
        fn thumbnail(&mut self, id: i64, im: &RgbImage) -> delivery::Result<()> {
            self.files
                .push((id, format!("{:x}", Sha256::digest(im.as_raw()))));
            Ok(())
        }
    }
    let mut out = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let v: Value = serde_json::from_str(&line?)?;
        let op = v["op"].as_str().ok_or("op")?;
        let result = match op {
            "collapse" => json!(record_cards::collapse_cards(v["rows"].as_array().unwrap())),
            "shift" => json!(pages::page_shift(
                &image(&v["a"])?,
                &image(&v["b"])?,
                v["expected"].as_f64()
            )?),
            "assemble" => {
                let mut p = vec![];
                for a in v["pages"].as_array().unwrap() {
                    p.push(Page {
                        offset: a["offset"].as_i64().unwrap() as i32,
                        image: image(&a["image"])?,
                        rows: serde_json::from_value(a["rows"].clone())?,
                    });
                }
                let (im, rows) = pages::assemble(&p)?;
                json!([format!("{:x}", Sha256::digest(im.as_raw())), rows])
            }
            "parse" => {
                let im = image(&v["image"])?;
                let rows: Vec<Row> = serde_json::from_value(v["rows"].clone())?;
                let head = v["header"].as_i64().map(|n| n as i32);
                match records::parse_record(&im, &rows, head, v["end"] == true) {
                    Ok(entries) => {
                        json!({"header":records::body_top(&rows),"loading":records::loading(&entries),"entries":entries.iter().map(describe).collect::<Vec<_>>() })
                    }
                    Err(e) => json!({"error":e.to_string()}),
                }
            }
            "read" => {
                let mut shots = vec![];
                for a in v["frames"].as_array().unwrap() {
                    shots.push((
                        image(&a["image"])?,
                        serde_json::from_value(a["rows"].clone())?,
                    ));
                }
                let mut feed = Feed {
                    shots,
                    n: 0,
                    ms: 0,
                    scroll: vec![],
                    positions: serde_json::from_value(v["positions"].clone())?,
                    fail: v["fail"] == true,
                };
                match window::read_pages(&mut feed, 3) {
                    Ok(entries) => {
                        json!({"entries":entries.iter().map(describe).collect::<Vec<_>>(),"scroll":feed.scroll})
                    }
                    Err(e) => json!({"error":e.to_string(),"scroll":feed.scroll}),
                }
            }
            "store" => {
                let path = Path::new(v["db"].as_str().unwrap());
                if !path.with_file_name("test-owned").is_file() {
                    return Err("private DB required".into());
                }
                let mut db = Connection::open(path)?;
                let card = &v["card"];
                let row = Card {
                    id: card["id"].as_i64().unwrap(),
                    question: card["question_id"].as_i64().unwrap(),
                    text: card["text"].as_str().unwrap_or_default().into(),
                    sender: card["sender"].as_str().unwrap().into(),
                    fingerprint: String::new(),
                    wait_until: 0,
                };
                let mut entries = vec![];
                let mut items = vec![];
                for e in v["entries"].as_array().unwrap() {
                    let crop = if let Some(_) = e["crop"].as_str() {
                        items.push((
                            PathBuf::from(e["path"].as_str().unwrap()),
                            e["ocr"].as_str().unwrap_or_default().to_owned(),
                        ));
                        Some(image(&e["crop"])?)
                    } else {
                        None
                    };
                    entries.push(records::Entry {
                        sender: e["sender"].as_str().unwrap_or_default().into(),
                        when: e["when"].as_str().unwrap_or_default().into(),
                        text: e["text"].as_str().unwrap_or_default().into(),
                        crop,
                        top: 0,
                        bottom: 0,
                    });
                }
                let mut material = Material {
                    items,
                    idx: 0,
                    files: vec![],
                };
                intake::store_record(
                    &mut db,
                    v["group"].as_str().unwrap(),
                    &row,
                    &entries,
                    &mut material,
                    v["at"].as_str().unwrap(),
                    v["moment"].as_f64().unwrap(),
                )?;
                json!(material.files)
            }
            _ => return Err("unexpected operation".into()),
        };
        serde_json::to_writer(&mut out, &result)?;
        writeln!(out)?;
        out.flush()?;
    }
    Ok(())
}
#[cfg(not(all(windows, feature = "native-ocr")))]
fn main() {
    panic!("requires native-ocr on Windows")
}
