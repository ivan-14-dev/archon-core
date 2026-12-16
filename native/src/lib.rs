//! Python bindings of the ARCHON native block codec (module `archon_native`).
//!
//! Every function releases the GIL while it compresses, hashes or decodes, so
//! Python threads run in parallel; the batch functions also spread the blocks
//! over native threads in a single call (small blocks, live streams).

pub mod codec;

use codec::{Codec, CodecError, Record};
use pyo3::exceptions::{PyNotImplementedError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyList, PyTuple};

fn codec_arg(name: &str) -> PyResult<Codec> {
    Codec::parse(name).ok_or_else(|| PyNotImplementedError::new_err(format!("codec {name:?} is not native")))
}

fn value_error(error: CodecError) -> PyErr {
    PyValueError::new_err(error.0)
}

/// (payload, original_size, codec, sha256 or None); a raw payload is `block` itself.
fn record_tuple<'py>(
    py: Python<'py>,
    block: &Bound<'py, PyBytes>,
    record: Record,
    checksum: bool,
) -> PyResult<Bound<'py, PyTuple>> {
    let payload = if record.codec == Codec::Raw {
        block.clone().into_any()
    } else {
        PyBytes::new(py, &record.payload).into_any()
    };
    let digest = match (checksum, record.checksum) {
        (true, Some(sum)) => PyBytes::new(py, &sum).into_any(),
        _ => py.None().into_bound(py),
    };
    PyTuple::new(
        py,
        [
            payload,
            record.original_size.into_pyobject(py)?.into_any(),
            record.codec.name().into_pyobject(py)?.into_any(),
            digest,
        ],
    )
}

/// encode(block, level, codec, checksum=True) -> (payload, original_size, codec, sha256 or None)
#[pyfunction]
#[pyo3(signature = (block, level, codec, checksum = true))]
fn encode<'py>(
    py: Python<'py>,
    block: &Bound<'py, PyBytes>,
    level: i32,
    codec: &str,
    checksum: bool,
) -> PyResult<Bound<'py, PyTuple>> {
    let codec = codec_arg(codec)?;
    let data = block.as_bytes();
    let record = py.detach(|| codec::encode_block(data, level, codec, checksum)).map_err(value_error)?;
    record_tuple(py, block, record, checksum)
}

/// encode_many(blocks, level, codec, threads) -> list of encode() tuples, in order
#[pyfunction]
fn encode_many<'py>(
    py: Python<'py>,
    blocks: Vec<Bound<'py, PyBytes>>,
    level: i32,
    codec: &str,
    threads: usize,
) -> PyResult<Bound<'py, PyList>> {
    let codec = codec_arg(codec)?;
    let views: Vec<&[u8]> = blocks.iter().map(|b| b.as_bytes()).collect();
    let results = py.detach(|| codec::parallel_map(&views, threads, |b| codec::encode_block(b, level, codec, true)));
    let mut tuples = Vec::with_capacity(results.len());
    for (block, result) in blocks.iter().zip(results) {
        tuples.push(record_tuple(py, block, result.map_err(value_error)?, true)?);
    }
    PyList::new(py, tuples)
}

/// decode_verified(payload, original_size, codec, checksum) -> bytes
#[pyfunction]
fn decode_verified<'py>(
    py: Python<'py>,
    payload: &Bound<'py, PyBytes>,
    original_size: usize,
    codec: &str,
    checksum: &Bound<'py, PyBytes>,
) -> PyResult<Bound<'py, PyBytes>> {
    let codec = codec_arg(codec)?;
    let (data, sum) = (payload.as_bytes(), checksum.as_bytes());
    // Same order as the Python code: the SHA-256 first, then the size checks,
    // then decoding straight into the new bytes object (nobody else can see it
    // yet, so the GIL can be released while it is written).
    py.detach(|| {
        if codec::sha256(data)[..] != *sum {
            Err(CodecError("ARCHON block checksum mismatch".into()))
        } else {
            Ok(())
        }
    })
    .map_err(value_error)?;
    if original_size > codec::MAX_BLOCK_SIZE {
        return Err(PyValueError::new_err("Original block size must be between 0 and 8 MiB"));
    }
    let mut failure = None;
    let bytes = PyBytes::new_with(py, original_size, |out| {
        if let Err(error) = py.detach(|| codec::decode_into(data, codec, out)) {
            failure = Some(error);
        }
        Ok(())
    })?;
    match failure {
        Some(error) => Err(value_error(error)),
        None => Ok(bytes),
    }
}

/// decode(payload, original_size, codec) -> bytes, for payloads the caller already
/// checked against their SHA-256 (the container reader does it while parsing).
#[pyfunction]
fn decode<'py>(
    py: Python<'py>,
    payload: &Bound<'py, PyBytes>,
    original_size: usize,
    codec: &str,
) -> PyResult<Bound<'py, PyBytes>> {
    let codec = codec_arg(codec)?;
    if original_size > codec::MAX_BLOCK_SIZE {
        return Err(PyValueError::new_err("Original block size must be between 0 and 8 MiB"));
    }
    let data = payload.as_bytes();
    let mut failure = None;
    let bytes = PyBytes::new_with(py, original_size, |out| {
        if let Err(error) = py.detach(|| codec::decode_into(data, codec, out)) {
            failure = Some(error);
        }
        Ok(())
    })?;
    match failure {
        Some(error) => Err(value_error(error)),
        None => Ok(bytes),
    }
}

/// decode_many([(payload, original_size, codec, checksum), ...], threads) -> list of bytes
#[pyfunction]
fn decode_many<'py>(
    py: Python<'py>,
    records: Vec<(Bound<'py, PyBytes>, usize, String, Bound<'py, PyBytes>)>,
    threads: usize,
) -> PyResult<Bound<'py, PyList>> {
    let mut items = Vec::with_capacity(records.len());
    for (payload, size, codec, checksum) in &records {
        items.push((payload.as_bytes(), *size, codec_arg(codec)?, checksum.as_bytes()));
    }
    let results = py.detach(|| {
        codec::parallel_map(&items, threads, |(p, s, c, sum)| codec::decode_verified(p, *s, *c, sum))
    });
    let mut out = Vec::with_capacity(results.len());
    for result in results {
        out.push(PyBytes::new(py, &result.map_err(value_error)?));
    }
    PyList::new(py, out)
}

/// sha256(data) -> bytes (SHA-NI / ARMv8 crypto instructions when available)
#[pyfunction]
fn sha256<'py>(py: Python<'py>, data: &Bound<'py, PyBytes>) -> Bound<'py, PyBytes> {
    let view = data.as_bytes();
    let digest = py.detach(|| codec::sha256(view));
    PyBytes::new(py, &digest)
}

/// looks_incompressible(block) -> bool
#[pyfunction]
fn looks_incompressible(py: Python<'_>, block: &Bound<'_, PyBytes>) -> bool {
    let view = block.as_bytes();
    py.detach(|| codec::looks_incompressible(view))
}

#[pymodule]
fn archon_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add("CODECS", ("raw", "zlib", "zstd"))?;
    m.add("ZSTD_VERSION", zstd_safe::version_string())?;
    m.add_function(wrap_pyfunction!(encode, m)?)?;
    m.add_function(wrap_pyfunction!(encode_many, m)?)?;
    m.add_function(wrap_pyfunction!(decode_verified, m)?)?;
    m.add_function(wrap_pyfunction!(decode, m)?)?;
    m.add_function(wrap_pyfunction!(decode_many, m)?)?;
    m.add_function(wrap_pyfunction!(sha256, m)?)?;
    m.add_function(wrap_pyfunction!(looks_incompressible, m)?)?;
    Ok(())
}
