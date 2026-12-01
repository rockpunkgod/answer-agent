use super::{BottomEvidence, DesktopWindow, NativeNavigation, lock};
use crate::cursor::{cases::CaseRecorder, chat, ledger, state};
use chrono::{Local, SecondsFormat};
use image::ImageEncoder;
use rusqlite::{Connection, OpenFlags};
use serde_json::json;

impl NativeNavigation {
    /// Diagnostic capture is best-effort. Only the last title-verified chat crop can be stored.
    pub fn record_failure(
        &self,
        d: &DesktopWindow,
        group: &str,
        reason: &str,
        bottom: Option<BottomEvidence>,
    ) {
        let Some(path) = &self.db_path else { return };
        let Some(data) = path.parent() else { return };
        let result = (|| -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
            let observed = Local::now().to_rfc3339_opts(SecondsFormat::Secs, false);
            let mut recorder = CaseRecorder::open(data)?;
            let mut observations = vec![];
            if let Some((name, layout, bitmap)) = &self.last_verified {
                if name == group {
                    let mut png = Vec::new();
                    image::codecs::png::PngEncoder::new_with_quality(
                        &mut png,
                        image::codecs::png::CompressionType::Fast,
                        image::codecs::png::FilterType::Adaptive,
                    )
                    .write_image(
                        bitmap.as_raw(),
                        bitmap.width(),
                        bitmap.height(),
                        image::ExtendedColorType::Rgb8,
                    )?;
                    recorder.remember_page(Some(&png))?;
                    let mut ocr = lock(d)?;
                    let raw = ocr.rows(bitmap, false, false)?;
                    let result = chat::parse_rows(
                        bitmap,
                        layout,
                        &raw,
                        &mut |im| ocr.rows(im, true, false).ok(),
                        None,
                        0,
                    )?;
                    let messages = result
                        .messages
                        .iter()
                        .map(|m| m.record())
                        .collect::<Vec<_>>();
                    observations = state::observations(&messages, &observed, 0);
                }
            }
            let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
            let saved = ledger::kv(&db, &format!("read_boundary:{group}"))?;
            let evidence=bottom.map_or_else(||json!({"confirmed":false}),|e|json!({"confirmed":e.confirmed,"stable":e.stable,"jump_button":e.jump,"gap_px":e.gap,"rounds":e.rounds}));
            recorder.record(group,reason,&json!({"view":observations,"saved":saved,"decision":{"outcome":"abort","ack_text":self.ack_text,"bottom":evidence}}))?;
            Ok(())
        })();
        if let Err(error) = result {
            eprintln!("读位异常记录无法保存（{error}）");
        }
    }
}
