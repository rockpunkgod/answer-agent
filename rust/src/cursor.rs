//! Read-boundary evidence is independent of delivery confirmation.
pub mod controls;
#[cfg(all(windows, feature = "native-ocr"))]
pub mod chat;
pub mod delivery;
#[cfg(all(windows, feature = "native-ocr"))]
pub mod desktop;
pub mod fingerprint;
pub mod journal;
pub mod layout;
pub mod ledger;
pub mod locator;
pub mod pixels;
pub mod queue;
pub mod receipts;
#[cfg(windows)]
pub mod wecom;
