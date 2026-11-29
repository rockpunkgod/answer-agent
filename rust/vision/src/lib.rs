//! Photo decoding and geometry for the Windows worker.
pub mod cache;
#[cfg(feature = "ocr")]
pub mod detector;
#[cfg(feature = "ocr")]
pub mod ocr;
#[cfg(feature = "ocr")]
pub mod paper;
#[cfg(feature = "ocr")]
pub mod ink;
#[cfg(feature = "ocr")]
pub mod desk;
#[cfg(feature = "ocr")]
pub mod bottom;
pub mod photos;
