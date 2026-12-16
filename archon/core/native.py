"""Optional native block codec (the ``archon-native`` package, written in Rust).

When installed, zstd blocks are encoded and every raw, zlib and zstd block is
verified and decoded natively, outside the GIL: the same bytes and the same
strict checks as the Python code (archon/core/entropy_coder.py), faster on
small blocks (live streams, messages). Without it, or with ``ARCHON_NATIVE=0``,
ARCHON runs in pure Python with identical results.

zlib and lzma blocks are still encoded in Python: CPython's zlib (often
zlib-ng) and the native one produce different, equally valid, streams, and
archives must not depend on whether the native package is installed.
"""

import os

_DISABLED = os.environ.get("ARCHON_NATIVE", "").strip().lower() in ("0", "false", "no", "off")

try:
    if _DISABLED:
        raise ImportError("disabled by ARCHON_NATIVE")
    import archon_native as _native
except ImportError:
    _native = None

AVAILABLE = _native is not None
ENCODE_CODECS = frozenset({"zstd"}) if AVAILABLE else frozenset()
DECODE_CODECS = frozenset({"raw", "zlib", "zstd"}) if AVAILABLE else frozenset()


def describe():
    """JSON-ready status of the native codec."""
    if not AVAILABLE:
        return {"available": False, "reason": "disabled (ARCHON_NATIVE=0)" if _DISABLED
                else "not installed (pip install archon-native)"}
    return {"available": True, "version": _native.__version__, "zstd": _native.ZSTD_VERSION,
            "encodes": sorted(ENCODE_CODECS), "decodes": sorted(DECODE_CODECS)}


def can_encode(block, level, codec):
    return codec in ENCODE_CODECS and type(block) is bytes and type(level) is int


def can_decode(payload, original_size, codec, checksum=b""):
    return (codec in DECODE_CODECS and type(payload) is bytes and type(checksum) is bytes
            and type(original_size) is int and 0 <= original_size)


def encode(block, level, codec, checksum):
    """(payload, original size, wire codec, SHA-256 of the payload or None)."""
    return _native.encode(block, level, codec, checksum)


def decode_verified(payload, original_size, codec, checksum):
    return _native.decode_verified(payload, original_size, codec, checksum)


def decode(payload, original_size, codec):
    """Strict decode of a payload whose SHA-256 the caller has already checked."""
    return _native.decode(payload, original_size, codec)
