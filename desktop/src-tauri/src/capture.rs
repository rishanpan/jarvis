// src/capture.rs
use std::io::Cursor;

use anyhow::{Context, Result};
use base64::{engine::general_purpose::STANDARD, Engine as _};
use image::{
    codecs::jpeg::JpegEncoder, imageops::FilterType, DynamicImage, ImageBuffer, Rgba,
};
use xcap::Monitor;

const MAX_LONG_EDGE: u32 = 1600;
const FALLBACK_LONG_EDGE: u32 = 1280;
/// ~1.5 MB ceiling on the base64-encoded payload.
const MAX_BASE64_BYTES: usize = 1_500_000;

#[derive(Debug, Clone, serde::Serialize)]
pub struct Capture {
    pub base64: String,
    pub width: u32,
    pub height: u32,
}

/// Captures the requested monitor (or primary monitor when `None`), resizes to <= 1600px on its
/// longest edge, encodes as JPEG under ~1.5 MB, and returns base64 + final dimensions.
///
/// Blocking platform APIs are isolated inside `tokio::task::spawn_blocking` when called from an
/// async runtime, or executed directly if invoked outside Tokio.
pub fn capture_screen(monitor: Option<usize>) -> Result<Capture> {
    if let Ok(handle) = tokio::runtime::Handle::try_current() {
        tokio::task::block_in_place(|| handle.block_on(capture_screen_async(monitor)))
    } else {
        capture_screen_blocking(monitor)
    }
}

/// Async-native entry point that runs the synchronous screen capture on a blocking worker thread.
pub async fn capture_screen_async(monitor: Option<usize>) -> Result<Capture> {
    tokio::task::spawn_blocking(move || capture_screen_blocking(monitor))
        .await
        .context("screen capture worker task panicked")?
}

fn capture_screen_blocking(monitor_idx: Option<usize>) -> Result<Capture> {
    #[cfg(target_os = "linux")]
    if !has_linux_display() {
        log::warn!("no X11/Wayland display detected on Linux; returning 1x1 fallback JPEG");
        return linux_headless_fallback();
    }

    let monitors = match Monitor::all() {
        Ok(list) => list,
        Err(err) => {
            #[cfg(target_os = "linux")]
            {
                log::warn!("Monitor::all() failed on Linux ({err}); returning 1x1 fallback JPEG");
                return linux_headless_fallback();
            }
            #[cfg(not(target_os = "linux"))]
            {
                return Err(anyhow::anyhow!("failed to enumerate monitors: {err}"));
            }
        }
    };

    if monitors.is_empty() {
        #[cfg(target_os = "linux")]
        {
            log::warn!("no monitors enumerated on Linux; returning 1x1 fallback JPEG");
            return linux_headless_fallback();
        }
        #[cfg(not(target_os = "linux"))]
        {
            anyhow::bail!("no monitors found");
        }
    }

    let selected = match monitor_idx {
        Some(idx) => monitors
            .get(idx)
            .with_context(|| format!("monitor index {idx} out of range (count={})", monitors.len()))?,
        None => monitors
            .iter()
            .find(|m| m.is_primary().unwrap_or(false))
            .unwrap_or(&monitors[0]),
    };

    let rgba = selected
        .capture_image()
        .context("failed to capture monitor framebuffer")?;

    let dyn_img = DynamicImage::ImageRgba8(rgba);
    encode_resize(&dyn_img)
}

#[cfg(target_os = "linux")]
fn has_linux_display() -> bool {
    std::env::var_os("DISPLAY").is_some() || std::env::var_os("WAYLAND_DISPLAY").is_some()
}

#[cfg(target_os = "linux")]
pub fn linux_headless_fallback() -> Result<Capture> {
    let pixel: ImageBuffer<Rgba<u8>, Vec<u8>> =
        ImageBuffer::from_pixel(1, 1, Rgba([0, 0, 0, 0]));
    let img = DynamicImage::ImageRgba8(pixel);
    encode_resize(&img)
}

/// Downscales `img` so its longest side is at most 1600 px (preserving aspect ratio via Lanczos3),
/// encodes as JPEG starting at quality 75, and steps down quality (60 -> 45) or resolution (1280 px)
/// until the base64 output is <= ~1.5 MB.
pub fn encode_resize(img: &DynamicImage) -> Result<Capture> {
    let scaled_1600 = resize_longest_edge(img, MAX_LONG_EDGE);

    for quality in [75u8, 60u8, 45u8] {
        let jpeg_bytes = encode_jpeg(&scaled_1600, quality)?;
        let b64 = STANDARD.encode(&jpeg_bytes);
        if b64.len() <= MAX_BASE64_BYTES {
            return Ok(Capture {
                base64: b64,
                width: scaled_1600.width(),
                height: scaled_1600.height(),
            });
        }
    }

    let scaled_1280 = resize_longest_edge(img, FALLBACK_LONG_EDGE);
    let jpeg_bytes = encode_jpeg(&scaled_1280, 45)?;
    let b64 = STANDARD.encode(&jpeg_bytes);

    Ok(Capture {
        base64: b64,
        width: scaled_1280.width(),
        height: scaled_1280.height(),
    })
}

fn resize_longest_edge(img: &DynamicImage, max_edge: u32) -> DynamicImage {
    let (w, h) = (img.width(), img.height());
    let longest = w.max(h);
    if longest <= max_edge || longest == 0 {
        return img.clone();
    }

    let scale = f64::from(max_edge) / f64::from(longest);
    let new_w = ((f64::from(w) * scale).round() as u32).max(1);
    let new_h = ((f64::from(h) * scale).round() as u32).max(1);

    img.resize_exact(new_w, new_h, FilterType::Lanczos3)
}

fn encode_jpeg(img: &DynamicImage, quality: u8) -> Result<Vec<u8>> {
    let rgb = img.to_rgb8();
    let mut buf = Cursor::new(Vec::new());
    let mut encoder = JpegEncoder::new_with_quality(&mut buf, quality);
    encoder
        .encode(
            rgb.as_raw(),
            rgb.width(),
            rgb.height(),
            image::ExtendedColorType::Rgb8,
        )
        .context("failed to encode JPEG frame")?;
    Ok(buf.into_inner())
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::{ImageBuffer, Rgb};

    #[test]
    fn test_encode_resize_produces_valid_jpeg_and_bounds_dimensions() {
        let mut img_buf: ImageBuffer<Rgb<u8>, Vec<u8>> = ImageBuffer::new(2000, 1000);
        for (x, y, pixel) in img_buf.enumerate_pixels_mut() {
            let r = ((x * 255) / 2000) as u8;
            let g = ((y * 255) / 1000) as u8;
            let b = (((x + y) * 255) / 3000) as u8;
            *pixel = Rgb([r, g, b]);
        }

        let dyn_img = DynamicImage::ImageRgb8(img_buf);
        let capture = encode_resize(&dyn_img).expect("encode_resize should succeed");

        assert_eq!(capture.width, 1600);
        assert_eq!(capture.height, 800);
        assert!(capture.width.max(capture.height) <= 1600);
        assert!(capture.base64.len() <= MAX_BASE64_BYTES);

        let decoded = STANDARD
            .decode(&capture.base64)
            .expect("base64 output must decode cleanly");
        assert!(decoded.len() >= 2, "JPEG output must contain SOI marker");
        assert_eq!(decoded[0], 0xFF);
        assert_eq!(decoded[1], 0xD8);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn test_linux_headless_fallback_produces_1x1_jpeg() {
        let cap = linux_headless_fallback().expect("fallback should succeed");
        assert_eq!(cap.width, 1);
        assert_eq!(cap.height, 1);
        let decoded = STANDARD.decode(&cap.base64).expect("valid base64");
        assert_eq!(&decoded[0..2], &[0xFF, 0xD8]);
    }
}
