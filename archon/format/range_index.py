"""Optional, checksummed sidecars for selected-block verification of v2 archives.

Building exhausts and decodes the entire archive. Reading checks the sidecar,
archive size/header/footer, and only selected frames, metadata, encoded payloads
and decoded bytes. It cannot detect damage in unread blocks and is NOT whole-file
verification or authentication: SHA-256 checksums are not signatures.

The fixed-record sidecar is loaded into memory, not searched on disk. Wire bytes
and entry counts are capped by MAX_INDEX_BYTES and MAX_INDEX_ENTRIES. Memory is
O(entries), with additional Python-object/copy overhead, plus one bounded archive
block; the wire-byte cap is not a process RAM cap. Archives must not be modified
concurrently with building/reading.
"""

import hashlib
import os
import struct
from pathlib import Path

from ..core.entropy_coder import EntropyCoder
from ..core.resource_limits import ResourceBudget
from ..streaming.stream_io import validate_block_size
from ..utils.file_io import atomic_binary_writer
from .container import ArchonContainer


MAX_INDEX_BYTES = 32 * 1024 * 1024
MAX_INDEX_ENTRIES = 100_000
INDEX_VERSION = 1
_MAGIC = b"ARXIDX00"
# magic, version, archive bytes, header bytes, original bytes, count, bindings
_HEADER = struct.Struct("<8sIQQQQ32s32s")
# original offset, frame offset, original/encoded/metadata sizes, codec, bindings
_ENTRY = struct.Struct("<QQIIIB3x32s32s32s")
_C = ArchonContainer


def _digest(data):
    return hashlib.sha256(data).digest()


def _different_paths(archive, index):
    if archive.resolve() == index.resolve() or (
        index.exists() and os.path.samefile(archive, index)
    ):
        raise ValueError("Index must not overwrite the archive")


def _open_archive(archive, buffering=-1):
    """Open a path, or an object store source (anything with ``open_archive()``)."""
    opener = getattr(archive, "open_archive", None)
    return opener() if opener is not None else open(archive, "rb", buffering=buffering)


def _archive_size(stream):
    size = getattr(stream, "object_size", None)
    return os.fstat(stream.fileno()).st_size if size is None else size


def _snapshot(stream):
    snapshot = getattr(stream, "snapshot", None)
    if snapshot is not None:
        return snapshot()
    stat = os.fstat(stream.fileno())
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class RangeIndex:
    """A validated index, immutable once parsed and safe to share between threads.

    It is bound to one archive by size, header and footer digests. ``etag`` is
    the footer digest: it changes whenever the archive content changes.
    """

    __slots__ = ("archive_size", "header_size", "original_size",
                 "header_hash", "footer_hash", "entries", "encoded_size")

    def __init__(self, archive_size, header_size, original_size,
                 header_hash, footer_hash, entries, encoded_size):
        self.archive_size = archive_size
        self.header_size = header_size
        self.original_size = original_size
        self.header_hash = header_hash
        self.footer_hash = footer_hash
        self.entries = tuple(entries)
        self.encoded_size = encoded_size

    @property
    def block_count(self):
        return len(self.entries)

    @property
    def etag(self):
        return self.footer_hash.hex()


def _build_encoded(archive, budget):
    coder = EntropyCoder()
    entries = bytearray()
    original_offset = count = 0
    with _open_archive(archive) as source:
        before = _snapshot(source)
        _, header = _C._read_header(source)
        for info, payload in _C._iter_records(source, header):
            budget.check_block(info.original_size)
            if count >= MAX_INDEX_ENTRIES or (
                _HEADER.size + len(entries) + _ENTRY.size + 32 > MAX_INDEX_BYTES
            ):
                raise ValueError("Range index exceeds resource limits")
            decoded = coder.decode(payload, info.original_size, {"coder": info.codec})
            next_offset = source.tell()
            source.seek(info.offset)
            frame = _C._read_exact(source, _C.BLOCK_HEADER_SIZE)
            metadata_size = next_offset - info.offset - _C.BLOCK_HEADER_SIZE - len(payload)
            metadata = _C._read_exact(source, metadata_size)
            source.seek(next_offset)
            entries.extend(_ENTRY.pack(
                original_offset, info.offset, info.original_size, len(payload),
                metadata_size, _C._CODECS[info.codec], _digest(frame),
                _digest(metadata), _digest(decoded),
            ))
            original_offset += info.original_size
            count += 1
            budget.check_time()
        archive_size = source.tell()
        source.seek(archive_size - _C.FOOTER_SIZE)
        footer = _C._read_exact(source, _C.FOOTER_SIZE)
        if before != _snapshot(source):
            raise ValueError("Archive changed while building the index")
    encoded = _HEADER.pack(
        _MAGIC, INDEX_VERSION, archive_size, len(header), original_offset, count,
        _digest(header), _digest(footer),
    ) + entries
    encoded += _digest(encoded)
    if len(encoded) > MAX_INDEX_BYTES:
        raise ValueError("Range index exceeds byte limit")
    return encoded, {
        "archive_bytes": archive_size, "original_bytes": original_offset,
        "blocks": count, "index_bytes": len(encoded),
    }


def build_index(archive_path, index_path=None, limits=None):
    """Verify/decode all blocks and atomically publish a v1 sidecar.

    The default destination is ``str(archive_path) + '.aidx'``. Existing archives
    and sidecars are preserved on verification or quota failure. Resource limits
    apply to every decoded block. Returns byte counts, block count and index_path.
    """
    archive = Path(archive_path)
    destination = Path(str(archive_path) + ".aidx" if index_path is None else index_path)
    budget = ResourceBudget(limits)
    _different_paths(archive, destination)
    encoded, stats = _build_encoded(archive, budget)
    budget.check_time()

    def before_replace():
        _different_paths(archive, destination)
        budget.check_time()

    with atomic_binary_writer(destination, before_replace=before_replace,
                              prefix=".archon-index-") as output:
        _C._write_all(output, encoded)
    return {"index_path": str(destination), **stats}


def build_memory_index(archive_path, limits=None):
    """Fully verify an archive and return its index without writing a sidecar.

    The cost is the same full decoding pass as ``build_index``. Later selected
    reads with the returned RangeIndex detect a replaced or resized archive.
    """
    budget = ResourceBudget(limits)
    archive = archive_path if hasattr(archive_path, "open_archive") else Path(archive_path)
    encoded, _ = _build_encoded(archive, budget)
    return _parse_index(encoded, budget)


def load_index(index_path, limits=None):
    """Load and validate a sidecar once, for reuse by several selected reads."""
    return _load_index(index_path, ResourceBudget(limits))


def _load_index(index_path, budget):
    with open(index_path, "rb") as source:
        if os.fstat(source.fileno()).st_size > MAX_INDEX_BYTES:
            raise ValueError("Range index exceeds byte limit")
        encoded = source.read(MAX_INDEX_BYTES + 1)
    budget.check_time()
    return _parse_index(encoded, budget)


def _parse_index(encoded, budget):
    if not _HEADER.size + 32 <= len(encoded) <= MAX_INDEX_BYTES:
        raise ValueError("Invalid range index size")
    if _digest(encoded[:-32]) != encoded[-32:]:
        raise ValueError("Range index checksum mismatch")
    magic, version, archive_size, header_size, original_size, count, header_hash, footer_hash = (
        _HEADER.unpack_from(encoded)
    )
    if magic != _MAGIC or version != INDEX_VERSION:
        raise ValueError("Unsupported range index version")
    if count > MAX_INDEX_ENTRIES:
        raise ValueError("Range index exceeds entry limit")
    if len(encoded) != _HEADER.size + count * _ENTRY.size + 32:
        raise ValueError("Range index count/size mismatch")
    if not _C.HEADER_SIZE <= header_size <= _C.HEADER_SIZE + _C.MAX_METADATA_SIZE:
        raise ValueError("Invalid indexed header size")
    if archive_size < header_size + _C.FOOTER_SIZE:
        raise ValueError("Invalid indexed archive size")
    entries = []
    expected_original, expected_frame = 0, header_size
    for position in range(_HEADER.size, len(encoded) - 32, _ENTRY.size):
        budget.check_time()
        entry = _ENTRY.unpack_from(encoded, position)
        original, frame, size, encoded_size, metadata_size, codec = entry[:6]
        if encoded[position + 29:position + 32] != b"\0\0\0":
            raise ValueError("Unsupported range index flags")
        if codec not in _C._CODEC_NAMES:
            raise ValueError("Unsupported indexed codec")
        _C._sizes(encoded_size, size, _C._CODEC_NAMES[codec])
        if metadata_size > _C.MAX_METADATA_SIZE:
            raise ValueError("Invalid indexed metadata size")
        if original != expected_original or frame != expected_frame:
            raise ValueError("Noncontiguous range index offsets")
        expected_original += size
        expected_frame += _C.BLOCK_HEADER_SIZE + metadata_size + encoded_size
        if expected_original > original_size or expected_frame > archive_size - _C.FOOTER_SIZE:
            raise ValueError("Indexed block exceeds archive bounds")
        entries.append(entry)
    if expected_original != original_size or expected_frame != archive_size - _C.FOOTER_SIZE:
        raise ValueError("Range index totals mismatch")
    return RangeIndex(archive_size, header_size, original_size,
                      header_hash, footer_hash, entries, len(encoded))


def stream_range(archive_path, index_path, start=0, end=None, block_size=4096, limits=None):
    """Yield a half-open decompressed range with ONLY selected-block verification.

    ``index_path`` is a sidecar path or a RangeIndex from load_index or
    build_memory_index; a shared RangeIndex avoids re-reading the sidecar.

    Empty/out-of-bounds ranges still check the index and archive header/footer.
    Quotas count full selected blocks decoded, not just yielded slices. Exhaust
    this iterator to verify every selected block; unread damage is not detected.
    """
    validate_block_size(block_size)
    start = 0 if start is None else start
    if type(start) is not int or start < 0:
        raise ValueError("start must be a nonnegative integer")
    if end is not None and (type(end) is not int or end < start):
        raise ValueError("end must be an integer greater than or equal to start")
    if index_path is None:
        raise ValueError("Selected verification requires an index_path")
    budget = ResourceBudget(limits)
    if isinstance(index_path, RangeIndex):
        loaded = index_path
        budget.check_time()
    else:
        loaded = _load_index(index_path, budget)
    archive_size, header_size, original_size = (
        loaded.archive_size, loaded.header_size, loaded.original_size)
    header_hash, footer_hash, entries = loaded.header_hash, loaded.footer_hash, loaded.entries
    coder = EntropyCoder()
    with _open_archive(archive_path, buffering=0) as source:
        if _archive_size(source) != archive_size:
            raise ValueError("Stale range index: archive size mismatch")
        _, header = _C._read_header(source)
        if len(header) != header_size or _digest(header) != header_hash:
            raise ValueError("Stale range index: header mismatch")
        source.seek(archive_size - _C.FOOTER_SIZE)
        footer = _C._read_exact(source, _C.FOOTER_SIZE)
        if _digest(footer) != footer_hash or _C._FOOTER.unpack(footer[:_C._FOOTER.size]) != (
            b"END2", len(entries), original_size, archive_size,
        ):
            raise ValueError("Stale range index: footer mismatch")
        stop = original_size if end is None else min(end, original_size)
        for entry in entries:
            budget.check_time()
            original, offset, size, encoded_size, metadata_size, codec, frame_hash, metadata_hash, decoded_hash = entry
            if original >= stop:
                break
            if original + size <= start or start >= stop:
                continue
            budget.check_block(size)
            source.seek(offset)
            frame = _C._read_exact(source, _C.BLOCK_HEADER_SIZE)
            marker, _, actual_codec, _, actual_size, actual_encoded, actual_metadata, checksum = (
                _C._BLOCK.unpack(frame)
            )
            if (
                _digest(frame) != frame_hash or marker != b"BLK2"
                or frame[13:16] != b"\0\0\0"
                or (actual_codec, actual_size, actual_encoded, actual_metadata)
                != (codec, size, encoded_size, metadata_size)
            ):
                raise ValueError("Selected block frame mismatch")
            metadata = _C._read_exact(source, metadata_size)
            if _digest(metadata) != metadata_hash:
                raise ValueError("Selected block metadata checksum mismatch")
            _C._parse_metadata(metadata)
            payload = _C._read_exact(source, encoded_size)
            if _digest(payload) != checksum:
                raise ValueError("Selected block payload checksum mismatch")
            decoded = coder.decode(payload, size, {"coder": _C._CODEC_NAMES[codec]})
            if _digest(decoded) != decoded_hash:
                raise ValueError("Selected block decoded checksum mismatch")
            budget.check_time()
            first, last = max(0, start - original), min(size, stop - original)
            for position in range(first, last, block_size):
                budget.check_time()
                yield decoded[position:min(position + block_size, last)]
        budget.check_time()
