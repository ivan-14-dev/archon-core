"""Bounded, lossless block codecs for ARCHON v2: raw, zlib, zstd and lzma.

zstd (RFC 8878) is the default wire codec when available: Python >= 3.14
ships it (``compression.zstd``); older versions use ``backports.zstd``. Without
it, ARCHON writes zlib and rejects zstd blocks with a clear error.

lzma blocks (``boost`` mode) are one filter byte (none, x86 branch converter,
or delta with its distance) followed by a raw LZMA2 stream, decoded with an
8 MiB dictionary. Stronger presets pick the filter and the literal context
from samples of each block.

``ans``, ``range`` and ``adaptive`` are compatibility parameter aliases for
standard zlib, not implementations of those codecs. Legacy ARCHON entropy
streams are unsupported; no recovery heuristics apply.
"""

import hashlib
import zlib
from typing import Dict

from . import native

try:
    import lzma as _lzma
except ImportError:  # Python built without liblzma
    _lzma = None

try:
    from compression import zstd as _zstd
except ImportError:
    try:
        from backports import zstd as _zstd
    except ImportError:
        _zstd = None


ZSTD_AVAILABLE = _zstd is not None
LZMA_AVAILABLE = _lzma is not None
CODECS = ("zstd", "zlib", "lzma")
DEFAULT_CODEC = "zstd" if ZSTD_AVAILABLE else "zlib"
BOOST_MODE = "boost"
# boost uses the largest block: the LZMA2 window never exceeds one block.
BOOST_BLOCK_SIZE = 8 * 1024 * 1024
_LZMA_EXTREME = 0x80000000  # lzma.PRESET_EXTREME

# Level per CompressionMode value and codec; shared by the engine, archon.codec
# and the live server so they all produce byte-identical archives. zstd 17 keeps
# about zlib 9's speed with 15-45% smaller output; 19 gains < 1% for half the speed.
# lzma levels are xz presets; boost is 9e (PRESET_EXTREME).
LEVELS = {
    "zstd": {"fast": 1, "balanced": 6, "ultra": 17, "boost": 22, "streaming": 1},
    "zlib": {"fast": 1, "balanced": 6, "ultra": 9, "boost": 9, "streaming": 1},
    "lzma": {"fast": 1, "balanced": 6, "ultra": 9, "boost": 9 | _LZMA_EXTREME, "streaming": 0},
}
LEVEL_FOR_MODE = LEVELS["zlib"]

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ZSTD_WINDOW_LOG_MAX = 23  # 8 MiB, the largest ARCHON block
_ZSTD_MAX_WINDOW = 1 << _ZSTD_WINDOW_LOG_MAX
_ZSTD_BLOCK_MAX = 128 * 1024

# Incompressible-data probe: before a costly attempt on a large block, compress
# evenly spaced samples at the fastest setting; when they do not shrink, the
# block is stored raw at a fraction of the cost (video, archives, random data).
_PROBE_MIN_BLOCK = 128 * 1024
_PROBE_SAMPLES = 8
_PROBE_SAMPLE_SIZE = 8 * 1024
_PROBE_RATIO = 0.98


def _mode_value(mode):
    return getattr(mode, "value", mode)


def resolve_codec(codec="auto", mode=None):
    """Return the wire codec name for ``codec`` ("auto", "zstd", "zlib" or "lzma").

    "auto" is lzma in boost mode (zstd, then zlib, without liblzma), else zstd
    when available, else zlib.
    """
    if codec is None or codec == "auto":
        if _mode_value(mode) == BOOST_MODE and LZMA_AVAILABLE:
            return "lzma"
        return DEFAULT_CODEC
    if codec not in CODECS:
        raise ValueError(f"Unsupported codec: {codec!r} (choose auto, zstd, zlib or lzma)")
    if codec == "zstd" and not ZSTD_AVAILABLE:
        raise ValueError(_ZSTD_MISSING)
    if codec == "lzma" and not LZMA_AVAILABLE:
        raise ValueError(_LZMA_MISSING)
    return codec


def level_for(mode, codec):
    """Compression level of ``codec`` for a CompressionMode value."""
    return LEVELS[codec][_mode_value(mode)]


def default_block_size(mode, default):
    """Block size used when the caller gives none: 8 MiB in boost mode."""
    return BOOST_BLOCK_SIZE if _mode_value(mode) == BOOST_MODE else default


def encoder_workspace(codec, level, block_size):
    """Estimated native memory of one block encoder, in bytes (for worker caps)."""
    if codec == "lzma" and level & 0x1F >= 2:
        # Binary-tree match finder: about 10.5 times the dictionary (one block).
        return 11 * _lzma_dict_size(block_size)
    if codec == "zstd" and level >= 17:
        return 7 * max(block_size, 1024 * 1024)
    return 0


_ZSTD_MISSING = ("The zstd codec needs Python >= 3.14 or the backports.zstd package "
                 "(pip install backports.zstd)")
_LZMA_MISSING = "The lzma codec needs a Python built with liblzma (the lzma module)"


def _probe(sample):
    if ZSTD_AVAILABLE:
        return len(_zstd.compress(sample, 1))
    return len(zlib.compress(sample, 1))


def looks_incompressible(block):
    """Cheap estimate on samples (~6% of a 1 MiB block); only a hint, never a codec."""
    size = len(block)
    if size < _PROBE_MIN_BLOCK:
        return False
    step = (size - _PROBE_SAMPLE_SIZE) // (_PROBE_SAMPLES - 1)
    with memoryview(block) as view:
        sample = b"".join(view[i * step:i * step + _PROBE_SAMPLE_SIZE] for i in range(_PROBE_SAMPLES))
    return _probe(sample) >= len(sample) * _PROBE_RATIO


def _costly(codec, level):
    # zlib and lzma spend as long on incompressible input as on text; zstd
    # detects it quickly at its fast levels.
    return codec in ("zlib", "lzma") or level >= 4


def _native_encode(coder, block, level, codec, checksum):
    payload, size, wire, digest = native.encode(block, level, codec, checksum)
    coder.performance_stats["raw_usage" if wire == "raw" else f"{codec}_usage"] += size
    coder.performance_stats["total_symbols"] += size
    return payload, size, wire, digest


def encode_record(coder, block, level, codec="zlib"):
    """Return (encoded, original size, wire codec, SHA-256 of the encoded payload)."""
    if native.can_encode(block, level, codec):
        return _native_encode(coder, block, level, codec, True)
    encoded, size, wire = encode_block(coder, block, level, codec)
    return encoded, size, wire, hashlib.sha256(encoded).digest()


def encode_block(coder, block, level, codec="zlib"):
    """Return an (encoded, original size, wire codec) record, raw if not smaller."""
    if native.can_encode(block, level, codec):
        return _native_encode(coder, block, level, codec, False)[:3]
    if _costly(codec, level) and looks_incompressible(block):
        coder.performance_stats["raw_usage"] += len(block)
        coder.performance_stats["total_symbols"] += len(block)
        return block, len(block), "raw"
    encoded = coder.encode(block, {"coder": codec, "level": level})
    return (encoded, len(block), codec) if len(encoded) < len(block) else (block, len(block), "raw")


def decode_verified(coder, payload, original_size, codec, checksum):
    """Check a payload against the SHA-256 of its block frame, then decode it.

    Thread-safe for a shared coder: decoding keeps no state.
    """
    if native.can_decode(payload, original_size, codec, checksum):
        return native.decode_verified(payload, original_size, codec, checksum)
    if hashlib.sha256(payload).digest() != checksum:
        raise ValueError("ARCHON block checksum mismatch")
    return coder.decode(payload, original_size, {"coder": codec})


def _check_zstd_frame(data, original_size):
    """ARCHON zstd blocks are one frame with an exact content size, a window of
    at most 8 MiB, no dictionary and no checksum (SHA-256 already covers the
    payload). The block headers are walked here, as in ``zstd.js``, so every
    reader rejects the same frames."""
    size = len(data)
    if size < 9 or data[:4] != _ZSTD_MAGIC:
        raise ValueError("Invalid zstd block: not a zstd frame")
    descriptor = data[4]
    if descriptor & 0x08:
        raise ValueError("Invalid zstd block: reserved frame header bit set")
    if descriptor & 0x03:
        raise ValueError("Invalid zstd block: dictionaries are not supported")
    if descriptor & 0x04:
        raise ValueError("Invalid zstd block: content checksums are not allowed")
    single_segment = descriptor & 0x20
    field = (1 if single_segment else 0, 2, 4, 8)[descriptor >> 6]
    if not field:
        raise ValueError("Invalid zstd block: missing frame content size")
    position = 5
    if not single_segment:
        base = 1 << (10 + (data[5] >> 3))
        window = base + base // 8 * (data[5] & 7)
        position = 6
    if position + field > size:
        raise ValueError("Invalid zstd block: truncated frame header")
    content_size = int.from_bytes(data[position:position + field], "little") + (256 if field == 2 else 0)
    if content_size != original_size:
        raise ValueError("Invalid zstd block: frame content size mismatch")
    if single_segment:
        window = content_size
    if window > _ZSTD_MAX_WINDOW:
        raise ValueError("Invalid zstd block: window size exceeds 8 MiB")
    position += field
    block_max = min(window, _ZSTD_BLOCK_MAX)
    stored = 0
    while True:
        if position + 3 > size:
            raise ValueError("Invalid zstd block: truncated block header")
        header = int.from_bytes(data[position:position + 3], "little")
        kind, length = (header >> 1) & 3, header >> 3
        position += 3
        if kind == 3:
            raise ValueError("Invalid zstd block: reserved block type")
        if length > block_max or (kind == 2 and length < 2):
            raise ValueError("Invalid zstd block: bad block size")
        if kind != 2:
            stored += length
            if stored > content_size:
                raise ValueError("Invalid zstd block: blocks exceed the content size")
        position += 1 if kind == 1 else length
        if position > size:
            raise ValueError("Invalid zstd block: truncated block")
        if header & 1:
            break
    if position != size:
        raise ValueError("Invalid zstd block: trailing data after the frame")


# lzma blocks: a filter byte, then a raw LZMA2 stream (never more than one
# 8 MiB dictionary). 0 = no filter, 1 = x86 branch converter (executables),
# 2 = delta, followed by the distance minus one (samples, pixels, channels).
_LZMA_DICT_MAX = 8 * 1024 * 1024
_LZMA_NONE, _LZMA_X86, _LZMA_DELTA = 0, 1, 2
_LZMA_TEXT = {"lc": 4, "lp": 0, "pb": 0}
_LZMA_CANDIDATES = (
    (b"\x00", None), (b"\x00", _LZMA_TEXT), (b"\x01", None),
    (b"\x02\x00", None), (b"\x02\x01", None), (b"\x02\x02", None), (b"\x02\x03", None),
)
_LZMA_PICK_MIN_BLOCK = 64 * 1024
_LZMA_PICK_PRESET = 6  # filters are picked from samples from this preset up
_LZMA_PICK_SAMPLES = 4
_LZMA_PICK_SAMPLE_MAX = 96 * 1024


def _lzma_dict_size(size):
    return max(4096, min(_LZMA_DICT_MAX, 1 << max(size - 1, 1).bit_length()))


def _lzma_prefilters(data):
    """Return (filters before LZMA2, header length) of an lzma block payload."""
    if not data:
        raise ValueError("Invalid lzma block: missing filter byte")
    kind = data[0]
    if kind == _LZMA_NONE:
        return [], 1
    if kind == _LZMA_X86:
        return [{"id": _lzma.FILTER_X86}], 1
    if kind == _LZMA_DELTA:
        if len(data) < 2:
            raise ValueError("Invalid lzma block: missing delta distance")
        return [{"id": _lzma.FILTER_DELTA, "dist": data[1] + 1}], 2
    raise ValueError("Invalid lzma block: unknown filter")


def _lzma_raw(data, header, level, options):
    lzma2 = {"id": _lzma.FILTER_LZMA2, "preset": level, "dict_size": _lzma_dict_size(len(data))}
    if options:
        lzma2.update(options)
    return _lzma.compress(data, format=_lzma.FORMAT_RAW,
                          filters=_lzma_prefilters(header)[0] + [lzma2])


def _lzma_pick(data):
    """Filter header and LZMA2 options that compress samples of ``data`` best."""
    size = len(data)
    piece = min(_LZMA_PICK_SAMPLE_MAX, size // (8 * _LZMA_PICK_SAMPLES))
    step = (size - piece) // (_LZMA_PICK_SAMPLES - 1)
    with memoryview(data) as view:
        sample = b"".join(view[i * step:i * step + piece] for i in range(_LZMA_PICK_SAMPLES))
    return min(_LZMA_CANDIDATES, key=lambda candidate: len(_lzma_raw(sample, candidate[0], 1, candidate[1])))


def _encode_lzma(data, level):
    if level & 0x1F >= _LZMA_PICK_PRESET and len(data) >= _LZMA_PICK_MIN_BLOCK:
        header, options = _lzma_pick(data)
    else:
        header, options = b"\x00", None
    return header + _lzma_raw(data, header, level, options)


def _decode_lzma(data, original_size):
    if not LZMA_AVAILABLE:
        raise ValueError(_LZMA_MISSING)
    prefilters, offset = _lzma_prefilters(data)
    try:
        decoder = _lzma.LZMADecompressor(format=_lzma.FORMAT_RAW, filters=prefilters + [
            {"id": _lzma.FILTER_LZMA2, "dict_size": _LZMA_DICT_MAX}])
        with memoryview(data) as view:
            decoded = decoder.decompress(view[offset:], max_length=original_size + 1)
    except _lzma.LZMAError as exc:
        raise ValueError(f"Invalid lzma block: {exc}") from exc
    if len(decoded) != original_size or not decoder.eof or decoder.unused_data:
        raise ValueError("Invalid lzma block: size, end of stream or trailing data")
    return decoded


class EntropyCoder:
    MAX_BLOCK_SIZE = 8 * 1024 * 1024
    MAX_COMPRESSED_SIZE = MAX_BLOCK_SIZE + 65536
    ZLIB_ALIASES = ("zlib", "ans", "range", "adaptive")

    def __init__(self):
        self.models = {}
        self.reset_stats()

    @classmethod
    def _codec(cls, params: Dict) -> str:
        if not isinstance(params, dict):
            raise ValueError("Codec parameters must be a dictionary")
        coder = params.get("coder", "zlib")
        if coder in ("raw", "zstd", "lzma"):
            return coder
        if coder in cls.ZLIB_ALIASES:
            return "zlib"
        raise ValueError(f"Unsupported codec: {coder!r}")

    @staticmethod
    def _size(size: int) -> None:
        if type(size) is not int or not 0 <= size <= EntropyCoder.MAX_BLOCK_SIZE:
            raise ValueError("Original block size must be between 0 and 8 MiB")

    def encode(self, data: bytes, params: Dict) -> bytes:
        codec = self._codec(params)
        if not isinstance(data, bytes):
            raise ValueError("Codec input must be bytes")
        self._size(len(data))
        if codec == "raw":
            result = data
        elif codec == "zlib":
            level = params.get("level", 6)
            if type(level) is not int or not -1 <= level <= 9:
                raise ValueError("zlib level must be an integer between -1 and 9")
            result = zlib.compress(data, level)
        elif codec == "lzma":
            if not LZMA_AVAILABLE:
                raise ValueError(_LZMA_MISSING)
            level = params.get("level", 6)
            if type(level) is not int or level & ~(_LZMA_EXTREME | 0x1F) or level & 0x1F > 9:
                raise ValueError("lzma level must be a preset between 0 and 9, optionally extreme")
            result = _encode_lzma(data, level)
        else:
            if not ZSTD_AVAILABLE:
                raise ValueError(_ZSTD_MISSING)
            level = params.get("level", 3)
            low, high = _zstd.CompressionParameter.compression_level.bounds()
            if type(level) is not int or not low <= level <= high:
                raise ValueError(f"zstd level must be an integer between {low} and {high}")
            # Library defaults already include the content size and omit the
            # checksum; ARCHON requires exactly that, so state it explicitly.
            result = _zstd.compress(data, options={
                _zstd.CompressionParameter.compression_level: level,
                _zstd.CompressionParameter.content_size_flag: 1,
                _zstd.CompressionParameter.checksum_flag: 0,
            })
        self.performance_stats[f"{codec}_usage"] += len(data)
        self.performance_stats["total_symbols"] += len(data)
        return result

    def decode(self, encoded_data: bytes, original_size: int, params: Dict) -> bytes:
        codec = self._codec(params)
        self._size(original_size)
        if not isinstance(encoded_data, (bytes, bytearray, memoryview)):
            raise ValueError("Encoded block must be bytes")
        if len(encoded_data) > self.MAX_COMPRESSED_SIZE:
            raise ValueError("Encoded block exceeds the size limit")
        if native.can_decode(encoded_data, original_size, codec):
            return native.decode(encoded_data, original_size, codec)
        if codec == "raw":
            if len(encoded_data) != original_size:
                raise ValueError("Raw block size mismatch")
            return bytes(encoded_data)
        if codec == "zstd":
            return self._decode_zstd(encoded_data, original_size)
        if codec == "lzma":
            return _decode_lzma(encoded_data, original_size)
        try:
            decoder = zlib.decompressobj()
            decoded = decoder.decompress(encoded_data, original_size + 1)
        except zlib.error as exc:
            raise ValueError("Invalid zlib block (legacy codecs are unsupported)") from exc
        if (
            len(decoded) != original_size
            or not decoder.eof
            or decoder.unused_data
            or decoder.unconsumed_tail
        ):
            raise ValueError("Invalid zlib block: size, end-of-stream or trailing data")
        return decoded

    @staticmethod
    def _decode_zstd(encoded_data, original_size):
        if not ZSTD_AVAILABLE:
            raise ValueError(_ZSTD_MISSING)
        _check_zstd_frame(encoded_data, original_size)
        try:
            decoder = _zstd.ZstdDecompressor(
                options={_zstd.DecompressionParameter.window_log_max: _ZSTD_WINDOW_LOG_MAX})
            decoded = decoder.decompress(encoded_data, max_length=original_size + 1)
        except _zstd.ZstdError as exc:
            raise ValueError(f"Invalid zstd block: {exc}") from exc
        if len(decoded) != original_size or not decoder.eof or decoder.unused_data:
            raise ValueError("Invalid zstd block: size, end-of-frame or trailing data")
        return decoded

    def get_performance_stats(self) -> Dict:
        stats = self.performance_stats.copy()
        total = stats["total_symbols"]
        for codec in ("ans", "range", "adaptive", "zlib", "zstd", "lzma", "raw"):
            stats[f"{codec}_ratio"] = stats[f"{codec}_usage"] / total if total else 0.0
        return stats

    def reset_stats(self):
        self.performance_stats = {
            "ans_usage": 0,
            "range_usage": 0,
            "adaptive_usage": 0,
            "zlib_usage": 0,
            "zstd_usage": 0,
            "lzma_usage": 0,
            "raw_usage": 0,
            "total_symbols": 0,
        }
