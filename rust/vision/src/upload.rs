//! Image bodies prepared for the two search providers before any transport.
use crate::photos::{PhotoResult, decode, jpeg_bytes, thumbnail};
use image::ImageFormat;
use std::borrow::Cow;

pub fn fit_for_upload(original: &[u8], long_edge: u32, limit: usize) -> PhotoResult<Cow<'_, [u8]>> {
    if original.len() <= limit {
        return Ok(Cow::Borrowed(original));
    }
    if long_edge == 0 {
        return Err("long edge must be positive".into());
    }
    let image = thumbnail(&decode(original)?, long_edge);
    for quality in [85, 75, 65, 55] {
        let bytes = jpeg_bytes(&image, quality, true)?;
        if bytes.len() <= limit || quality == 55 {
            return Ok(Cow::Owned(bytes));
        }
    }
    unreachable!("the final JPEG is returned at quality 55")
}

pub fn youdao_upload(original: &[u8]) -> PhotoResult<Cow<'_, [u8]>> {
    let format = image::guess_format(original)?;
    // Decode before returning unchanged bytes, since the service charges per upload.
    let decoded = decode(original)?;
    if matches!(
        format,
        ImageFormat::Jpeg | ImageFormat::Png | ImageFormat::Bmp
    ) && original.len().div_ceil(3) < 1_250_000
    {
        return Ok(Cow::Borrowed(original));
    }
    Ok(Cow::Owned(jpeg_bytes(
        &thumbnail(&decoded, 3000),
        92,
        false,
    )?))
}
