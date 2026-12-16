//! ARCHON v2 block codec: the per-block work of the format, without Python.
//!
//! Mirrors `archon/core/entropy_coder.py` exactly (codecs, levels, probe,
//! strict decoding and error messages) so both implementations accept and
//! reject the same blocks. lzma is not handled here: callers fall back to the
//! Python implementation for it.

use sha2::{Digest, Sha256};
use std::fmt;

/// Largest original block (8 MiB) and largest encoded payload (+ 64 KiB).
pub const MAX_BLOCK_SIZE: usize = 8 * 1024 * 1024;
pub const MAX_COMPRESSED_SIZE: usize = MAX_BLOCK_SIZE + 65536;

const ZSTD_MAGIC: [u8; 4] = [0x28, 0xb5, 0x2f, 0xfd];
const ZSTD_WINDOW_LOG_MAX: u32 = 23;
const ZSTD_MAX_WINDOW: u64 = 1 << ZSTD_WINDOW_LOG_MAX;
const ZSTD_BLOCK_MAX: u64 = 128 * 1024;
/// Prefix of errors reported by libzstd itself (same text as the Python code).
pub const ZSTD_LIBRARY_ERROR: &str = "Invalid zstd block: Unable to decompress Zstandard data: ";

// Incompressible-data probe (see looks_incompressible in entropy_coder.py).
const PROBE_MIN_BLOCK: usize = 128 * 1024;
const PROBE_SAMPLES: usize = 8;
const PROBE_SAMPLE_SIZE: usize = 8 * 1024;
const PROBE_RATIO: f64 = 0.98;

/// Wire codecs handled natively.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Codec {
    Raw,
    Zlib,
    Zstd,
}

impl Codec {
    pub fn parse(name: &str) -> Option<Codec> {
        match name {
            "raw" => Some(Codec::Raw),
            "zlib" => Some(Codec::Zlib),
            "zstd" => Some(Codec::Zstd),
            _ => None,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            Codec::Raw => "raw",
            Codec::Zlib => "zlib",
            Codec::Zstd => "zstd",
        }
    }
}

/// Errors carry the exact messages of the Python implementation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CodecError(pub String);

impl fmt::Display for CodecError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for CodecError {}

fn err<T>(message: impl Into<String>) -> Result<T, CodecError> {
    Err(CodecError(message.into()))
}

/// One encoded block: payload, original size, wire codec and SHA-256 of the
/// payload (when asked for). For `Codec::Raw` the payload is the input block
/// itself and `payload` is empty.
#[derive(Debug, Clone)]
pub struct Record {
    pub payload: Vec<u8>,
    pub original_size: usize,
    pub codec: Codec,
    pub checksum: Option<[u8; 32]>,
}

pub fn sha256(data: &[u8]) -> [u8; 32] {
    Sha256::digest(data).into()
}

pub fn zstd_level_bounds() -> (i32, i32) {
    (zstd_safe::min_c_level(), zstd_safe::max_c_level())
}

fn check_level(codec: Codec, level: i32) -> Result<(), CodecError> {
    match codec {
        Codec::Zlib if !(-1..=9).contains(&level) => {
            err("zlib level must be an integer between -1 and 9")
        }
        Codec::Zstd => {
            let (low, high) = zstd_level_bounds();
            if (low..=high).contains(&level) {
                Ok(())
            } else {
                err(format!("zstd level must be an integer between {low} and {high}"))
            }
        }
        _ => Ok(()),
    }
}

thread_local! {
    // One zstd context per thread, reused from block to block: the workspace
    // is allocated once instead of for every block.
    static ZSTD_CCTX: std::cell::RefCell<Option<zstd_safe::CCtx<'static>>> = const { std::cell::RefCell::new(None) };
    static ZSTD_DCTX: std::cell::RefCell<Option<zstd_safe::DCtx<'static>>> = const { std::cell::RefCell::new(None) };
}

fn zstd_error(code: usize) -> CodecError {
    CodecError(format!("zstd: {}", zstd_safe::get_error_name(code)))
}

fn zstd_compress(data: &[u8], level: i32) -> Result<Vec<u8>, CodecError> {
    use zstd_safe::{CCtx, CParameter, ResetDirective};
    ZSTD_CCTX.with(|cell| {
        let mut slot = cell.borrow_mut();
        if slot.is_none() {
            *slot = Some(CCtx::try_create().ok_or_else(|| CodecError("zstd: out of memory".into()))?);
        }
        let ctx = slot.as_mut().expect("context created above");
        ctx.reset(ResetDirective::SessionAndParameters).map_err(zstd_error)?;
        // The library defaults already write the content size and omit the
        // checksum; ARCHON requires exactly that, so state it explicitly.
        for parameter in [
            CParameter::CompressionLevel(level),
            CParameter::ContentSizeFlag(true),
            CParameter::ChecksumFlag(false),
        ] {
            ctx.set_parameter(parameter).map_err(zstd_error)?;
        }
        let mut out = Vec::with_capacity(zstd_safe::compress_bound(data.len()));
        ctx.compress2(&mut out, data).map_err(zstd_error)?;
        Ok(out)
    })
}

fn with_dctx<R>(f: impl FnOnce(&mut zstd_safe::DCtx<'static>) -> Result<R, CodecError>) -> Result<R, CodecError> {
    use zstd_safe::{DCtx, DParameter, ResetDirective};
    ZSTD_DCTX.with(|cell| {
        let mut slot = cell.borrow_mut();
        if slot.is_none() {
            *slot = Some(DCtx::try_create().ok_or_else(|| CodecError("zstd: out of memory".into()))?);
        }
        let ctx = slot.as_mut().expect("context created above");
        ctx.reset(ResetDirective::SessionAndParameters).map_err(zstd_error)?;
        ctx.set_parameter(DParameter::WindowLogMax(ZSTD_WINDOW_LOG_MAX))
            .map_err(|code| CodecError(format!("{ZSTD_LIBRARY_ERROR}{}", zstd_safe::get_error_name(code))))?;
        f(ctx)
    })
}

fn zlib_compress(data: &[u8], level: i32) -> Result<Vec<u8>, CodecError> {
    use flate2::{Compress, Compression, FlushCompress, Status};
    let level = if level < 0 { Compression::default() } else { Compression::new(level as u32) };
    let mut compressor = Compress::new(level, true);
    // zlib's worst case: about 0.03% + 11 bytes of expansion; keep a margin.
    let mut out = Vec::with_capacity(data.len() + data.len() / 1000 + 64);
    loop {
        let consumed = compressor.total_in() as usize;
        let status = compressor
            .compress_vec(&data[consumed..], &mut out, FlushCompress::Finish)
            .map_err(|e| CodecError(format!("zlib: {e}")))?;
        match status {
            Status::StreamEnd => return Ok(out),
            _ => out.reserve(out.capacity().max(4096)),
        }
    }
}

fn probe_size(sample: &[u8]) -> usize {
    // Same probe as Python: zstd level 1 when zstd is available (always here).
    zstd_compress(sample, 1).map(|v| v.len()).unwrap_or(sample.len())
}

/// Cheap estimate on 8 evenly spaced 8 KiB samples; only a hint, never a codec.
pub fn looks_incompressible(block: &[u8]) -> bool {
    let size = block.len();
    if size < PROBE_MIN_BLOCK {
        return false;
    }
    let step = (size - PROBE_SAMPLE_SIZE) / (PROBE_SAMPLES - 1);
    let mut sample = Vec::with_capacity(PROBE_SAMPLES * PROBE_SAMPLE_SIZE);
    for i in 0..PROBE_SAMPLES {
        sample.extend_from_slice(&block[i * step..i * step + PROBE_SAMPLE_SIZE]);
    }
    probe_size(&sample) as f64 >= sample.len() as f64 * PROBE_RATIO
}

fn costly(codec: Codec, level: i32) -> bool {
    // zlib spends as long on incompressible input as on text; zstd detects it
    // quickly at its fast levels.
    codec == Codec::Zlib || level >= 4
}

/// Encode one block: raw when it does not shrink (or looks incompressible),
/// plus, with `checksum`, the SHA-256 of the payload that goes into the frame.
pub fn encode_block(block: &[u8], level: i32, codec: Codec, checksum: bool) -> Result<Record, CodecError> {
    if block.len() > MAX_BLOCK_SIZE {
        return err("Original block size must be between 0 and 8 MiB");
    }
    check_level(codec, level)?;
    // Raw records keep an empty payload: the payload *is* the input block, so
    // callers return their input object instead of a copy.
    let digest = |data: &[u8]| if checksum { Some(sha256(data)) } else { None };
    let raw = |block: &[u8]| Record {
        payload: Vec::new(),
        original_size: block.len(),
        codec: Codec::Raw,
        checksum: digest(block),
    };
    if codec == Codec::Raw || (costly(codec, level) && looks_incompressible(block)) {
        return Ok(raw(block));
    }
    let encoded = match codec {
        Codec::Zstd => zstd_compress(block, level)?,
        Codec::Zlib => zlib_compress(block, level)?,
        Codec::Raw => unreachable!(),
    };
    if encoded.len() < block.len() {
        let checksum = digest(&encoded);
        Ok(Record { payload: encoded, original_size: block.len(), codec, checksum })
    } else {
        Ok(raw(block))
    }
}

/// Walk the zstd frame and block headers (as `_check_zstd_frame` and
/// `zstd.js` do) so every reader rejects the same frames: one frame, exact
/// content size, window <= 8 MiB, no dictionary, no checksum, no trailing data.
pub fn check_zstd_frame(data: &[u8], original_size: usize) -> Result<(), CodecError> {
    let size = data.len();
    if size < 9 || data[..4] != ZSTD_MAGIC {
        return err("Invalid zstd block: not a zstd frame");
    }
    let descriptor = data[4];
    if descriptor & 0x08 != 0 {
        return err("Invalid zstd block: reserved frame header bit set");
    }
    if descriptor & 0x03 != 0 {
        return err("Invalid zstd block: dictionaries are not supported");
    }
    if descriptor & 0x04 != 0 {
        return err("Invalid zstd block: content checksums are not allowed");
    }
    let single_segment = descriptor & 0x20 != 0;
    let field: usize = [if single_segment { 1 } else { 0 }, 2, 4, 8][(descriptor >> 6) as usize];
    if field == 0 {
        return err("Invalid zstd block: missing frame content size");
    }
    let mut position = 5;
    let mut window: u64 = 0;
    if !single_segment {
        let byte = data[5] as u64;
        let base: u64 = 1 << (10 + (byte >> 3));
        window = base + base / 8 * (byte & 7);
        position = 6;
    }
    if position + field > size {
        return err("Invalid zstd block: truncated frame header");
    }
    let mut content_size: u64 = 0;
    for (i, byte) in data[position..position + field].iter().enumerate() {
        content_size |= (*byte as u64) << (8 * i);
    }
    if field == 2 {
        content_size += 256;
    }
    if content_size != original_size as u64 {
        return err("Invalid zstd block: frame content size mismatch");
    }
    if single_segment {
        window = content_size;
    }
    if window > ZSTD_MAX_WINDOW {
        return err("Invalid zstd block: window size exceeds 8 MiB");
    }
    position += field;
    let block_max = window.min(ZSTD_BLOCK_MAX);
    let mut stored: u64 = 0;
    loop {
        if position + 3 > size {
            return err("Invalid zstd block: truncated block header");
        }
        let header = data[position] as u32 | (data[position + 1] as u32) << 8 | (data[position + 2] as u32) << 16;
        let kind = (header >> 1) & 3;
        let length = (header >> 3) as u64;
        position += 3;
        if kind == 3 {
            return err("Invalid zstd block: reserved block type");
        }
        if length > block_max || (kind == 2 && length < 2) {
            return err("Invalid zstd block: bad block size");
        }
        if kind != 2 {
            stored += length;
            if stored > content_size {
                return err("Invalid zstd block: blocks exceed the content size");
            }
        }
        position += if kind == 1 { 1 } else { length as usize };
        if position > size {
            return err("Invalid zstd block: truncated block");
        }
        if header & 1 != 0 {
            break;
        }
    }
    if position != size {
        return err("Invalid zstd block: trailing data after the frame");
    }
    Ok(())
}

fn zstd_decode(data: &[u8], original_size: usize) -> Result<Vec<u8>, CodecError> {
    check_zstd_frame(data, original_size)?;
    let mut out = Vec::with_capacity(original_size);
    let written = with_dctx(|ctx| {
        ctx.decompress(&mut out, data)
            .map_err(|code| CodecError(format!("{ZSTD_LIBRARY_ERROR}{}", zstd_safe::get_error_name(code))))
    })?;
    if written != original_size || out.len() != original_size {
        return err("Invalid zstd block: size, end-of-frame or trailing data");
    }
    Ok(out)
}

fn zlib_decode(data: &[u8], original_size: usize) -> Result<Vec<u8>, CodecError> {
    use flate2::{Decompress, FlushDecompress, Status};
    let mut decoder = Decompress::new(true);
    // One byte more than announced, to detect oversized streams.
    let mut out = Vec::with_capacity(original_size + 1);
    let status = decoder
        .decompress_vec(data, &mut out, FlushDecompress::Finish)
        .map_err(|_| CodecError("Invalid zlib block (legacy codecs are unsupported)".into()))?;
    if out.len() != original_size || status != Status::StreamEnd || decoder.total_in() as usize != data.len() {
        return err("Invalid zlib block: size, end-of-stream or trailing data");
    }
    Ok(out)
}

/// Strict decode into `out`, which must be exactly `original_size` bytes long
/// (lets the bindings decode straight into the final Python bytes object).
pub fn decode_into(payload: &[u8], codec: Codec, out: &mut [u8]) -> Result<(), CodecError> {
    let original_size = out.len();
    if original_size > MAX_BLOCK_SIZE {
        return err("Original block size must be between 0 and 8 MiB");
    }
    if payload.len() > MAX_COMPRESSED_SIZE {
        return err("Encoded block exceeds the size limit");
    }
    match codec {
        Codec::Raw => {
            if payload.len() != original_size {
                return err("Raw block size mismatch");
            }
            out.copy_from_slice(payload);
            Ok(())
        }
        Codec::Zstd => {
            check_zstd_frame(payload, original_size)?;
            let written = with_dctx(|ctx| {
                ctx.decompress(out, payload).map_err(|code| {
                    CodecError(format!("{ZSTD_LIBRARY_ERROR}{}", zstd_safe::get_error_name(code)))
                })
            })?;
            if written != original_size {
                return err("Invalid zstd block: size, end-of-frame or trailing data");
            }
            Ok(())
        }
        Codec::Zlib => {
            use flate2::{Decompress, FlushDecompress, Status};
            let mut decoder = Decompress::new(true);
            let status = decoder
                .decompress(payload, out, FlushDecompress::Finish)
                .map_err(|_| CodecError("Invalid zlib block (legacy codecs are unsupported)".into()))?;
            if status != Status::StreamEnd
                || decoder.total_out() as usize != original_size
                || decoder.total_in() as usize != payload.len()
            {
                return err("Invalid zlib block: size, end-of-stream or trailing data");
            }
            Ok(())
        }
    }
}

/// Decode one payload after checking it against the SHA-256 of its block frame.
pub fn decode_verified(
    payload: &[u8],
    original_size: usize,
    codec: Codec,
    checksum: &[u8],
) -> Result<Vec<u8>, CodecError> {
    if sha256(payload)[..] != *checksum {
        return err("ARCHON block checksum mismatch");
    }
    decode(payload, original_size, codec)
}

/// Strict decode without the checksum step (callers that verified already).
pub fn decode(payload: &[u8], original_size: usize, codec: Codec) -> Result<Vec<u8>, CodecError> {
    if original_size > MAX_BLOCK_SIZE {
        return err("Original block size must be between 0 and 8 MiB");
    }
    if payload.len() > MAX_COMPRESSED_SIZE {
        return err("Encoded block exceeds the size limit");
    }
    match codec {
        Codec::Raw => {
            if payload.len() != original_size {
                return err("Raw block size mismatch");
            }
            Ok(payload.to_vec())
        }
        Codec::Zstd => zstd_decode(payload, original_size),
        Codec::Zlib => zlib_decode(payload, original_size),
    }
}

/// Run `f` over `items` on up to `threads` OS threads, keeping the order.
///
/// Threads take the next unclaimed item from a shared counter, so blocks of
/// very different cost (text next to video) keep every thread busy.
pub fn parallel_map<T: Sync, R: Send>(items: &[T], threads: usize, f: impl Fn(&T) -> R + Sync) -> Vec<R> {
    use std::sync::atomic::{AtomicUsize, Ordering};
    let threads = threads.clamp(1, items.len().max(1));
    if threads == 1 {
        return items.iter().map(&f).collect();
    }
    let next = AtomicUsize::new(0);
    let mut slots: Vec<Option<R>> = std::iter::repeat_with(|| None).take(items.len()).collect();
    std::thread::scope(|scope| {
        let handles: Vec<_> = (0..threads)
            .map(|_| {
                let (f, next) = (&f, &next);
                scope.spawn(move || {
                    let mut done = Vec::new();
                    loop {
                        let index = next.fetch_add(1, Ordering::Relaxed);
                        if index >= items.len() {
                            return done;
                        }
                        done.push((index, f(&items[index])));
                    }
                })
            })
            .collect();
        for handle in handles {
            for (index, result) in handle.join().expect("archon-native worker panicked") {
                slots[index] = Some(result);
            }
        }
    });
    slots.into_iter().map(|slot| slot.expect("every item is processed")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text(size: usize) -> Vec<u8> {
        b"ARCHON verified blocks; ".iter().cycle().take(size).copied().collect()
    }

    fn noise(size: usize) -> Vec<u8> {
        let mut state: u64 = 0x9e3779b97f4a7c15;
        (0..size)
            .map(|_| {
                state ^= state << 13;
                state ^= state >> 7;
                state ^= state << 17;
                state as u8
            })
            .collect()
    }

    #[test]
    fn roundtrip_every_codec() {
        for codec in [Codec::Raw, Codec::Zlib, Codec::Zstd] {
            for size in [0, 1, 513, 65536, 1 << 20] {
                let data = text(size);
                let record = encode_block(&data, 6, codec, true).unwrap();
                let payload = if record.codec == Codec::Raw { data.clone() } else { record.payload.clone() };
                let out = decode_verified(&payload, size, record.codec, &record.checksum.unwrap()).unwrap();
                assert_eq!(out, data, "{codec:?} {size}");
            }
        }
    }

    #[test]
    fn incompressible_is_raw() {
        let data = noise(1 << 20);
        assert_eq!(encode_block(&data, 6, Codec::Zstd, false).unwrap().codec, Codec::Raw);
        assert_eq!(encode_block(&data, 1, Codec::Zlib, false).unwrap().codec, Codec::Raw);
    }

    #[test]
    fn rejects_tampering() {
        let data = text(100_000);
        let record = encode_block(&data, 3, Codec::Zstd, true).unwrap();
        let mut bad = record.payload.clone();
        bad[20] ^= 1;
        assert_eq!(
            decode_verified(&bad, data.len(), Codec::Zstd, &record.checksum.unwrap()).unwrap_err().0,
            "ARCHON block checksum mismatch"
        );
        assert!(decode(&record.payload, data.len() + 1, Codec::Zstd).is_err());
        let mut trailing = record.payload.clone();
        trailing.push(0);
        assert!(decode(&trailing, data.len(), Codec::Zstd).is_err());
        let zlib = encode_block(&data, 6, Codec::Zlib, false).unwrap();
        assert!(decode(&zlib.payload, data.len() - 1, Codec::Zlib).is_err());
        assert!(decode(b"abc", 4, Codec::Raw).is_err());
    }

    #[test]
    fn decode_into_matches_decode() {
        for codec in [Codec::Raw, Codec::Zlib, Codec::Zstd] {
            let data = text(300_000);
            let record = encode_block(&data, 6, codec, false).unwrap();
            let payload = if record.codec == Codec::Raw { data.clone() } else { record.payload.clone() };
            let mut out = vec![0u8; data.len()];
            decode_into(&payload, record.codec, &mut out).unwrap();
            assert_eq!(out, data);
            let mut short = vec![0u8; data.len() - 1];
            assert!(decode_into(&payload, record.codec, &mut short).is_err());
            let mut long = vec![0u8; data.len() + 1];
            assert!(decode_into(&payload, record.codec, &mut long).is_err());
        }
    }

    #[test]
    fn parallel_map_keeps_order() {
        let items: Vec<usize> = (0..1000).collect();
        assert_eq!(parallel_map(&items, 4, |x| x * 2), items.iter().map(|x| x * 2).collect::<Vec<_>>());
    }
}
