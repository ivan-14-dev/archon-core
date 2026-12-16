"""Strict little-endian ARCHON v2 framing, with bounded streaming reads.

The header and JSON metadata have a SHA-256 checksum. Each block has a payload
SHA-256; the footer authenticates accidental changes to *all* preceding bytes
and its own size/count fields with SHA-256. With the DIGEST_CHAIN header flag
the footer digest covers the header and every block frame and metadata but not
the payloads, which are bound by their own SHA-256 stored in each frame: every
byte is still covered, payloads are hashed once (and can be checked in
parallel). These are integrity checks, not cryptographic authentication
against an attacker able to rewrite the archive. Only v2 is supported. Encoded
zlib/zstd payloads are opaque to this framing layer; EntropyCoder validates
their decompressed size and stream termination.

Parsing is sans-I/O: ``_header_parser`` and ``_records_parser`` are generators
that request exact byte counts (``_body_parser`` continues after a header).
``_feed`` drives them from a blocking stream
(never reading ahead); archon.codec.Decompressor drives the same parsers with
pushed bytes, so both paths share every validation rule. ``_Encoder`` is the
matching incremental writer.
"""

import hashlib
import io
import json
import math
import struct
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Dict, List, Optional, Tuple

from ..utils.file_io import atomic_binary_writer


class BlockFlags(IntEnum):
    COMPRESSED = 0x01
    ENCRYPTED = 0x02
    STREAMING = 0x04
    MODEL_INCLUDED = 0x08
    CHECKSUMMED = 0x10
    INDEXED = 0x20


@dataclass
class BlockInfo:
    offset: int
    compressed_size: int
    original_size: int
    flags: int
    checksum: bytes
    pipeline_id: int
    model_delta: Optional[bytes] = None
    metadata: Optional[Dict] = None
    codec: str = "zlib"
    block_id: int = 0


class ArchonContainer:
    MAGIC = b"ARCHON\x00\x02"
    VERSION = 2
    MAX_BLOCK_SIZE = 8 * 1024 * 1024
    MAX_COMPRESSED_SIZE = MAX_BLOCK_SIZE + 65536
    MAX_METADATA_SIZE = 1024 * 1024
    _HEADER = struct.Struct("<8sHHI")
    _BLOCK = struct.Struct("<4sQB3xIIII32s")
    _FOOTER = struct.Struct("<4sQQQ")
    HEADER_SIZE = _HEADER.size + 32
    BLOCK_HEADER_SIZE = _BLOCK.size
    FOOTER_SIZE = _FOOTER.size + 32
    _CODECS = {"raw": 0, "zlib": 1, "zstd": 2, "lzma": 3}
    _CODEC_NAMES = {value: name for name, value in _CODECS.items()}
    _MIN_ENCODED = {"zlib": 8, "zstd": 9, "lzma": 2}
    DIGEST_CHAIN = 0x0001  # header flag: the footer digest skips payload bytes
    KNOWN_FLAGS = DIGEST_CHAIN

    def __init__(self):
        self.magic = self.MAGIC
        self.version = self.VERSION
        self.flags = 0
        self.metadata: Dict[str, Any] = {}
        self.blocks: List[BlockInfo] = []
        self.block_data: List[bytes] = []
        self.index_offset = 0
        self.checksum = b""
        self.global_checksum = b""
        self._state_checksum = b""
        self.creation_time = 0

    @classmethod
    def _metadata_bytes(cls, metadata):
        if not isinstance(metadata, dict):
            raise ValueError("Metadata must be a JSON object")
        try:
            encoded = json.dumps(
                metadata, ensure_ascii=False, allow_nan=False,
                sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise ValueError("Invalid JSON metadata") from exc
        if len(encoded) > cls.MAX_METADATA_SIZE:
            raise ValueError("Metadata exceeds 1 MiB")
        return encoded

    @staticmethod
    def _parse_metadata(encoded):
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError("Duplicate metadata key")
                result[key] = value
            return result

        def invalid_constant(value):
            raise ValueError(f"Invalid JSON constant: {value}")

        def finite_float(value):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("Non-finite JSON number")
            return number

        try:
            metadata = json.loads(
                str(encoded, "utf-8"), object_pairs_hook=pairs,
                parse_constant=invalid_constant, parse_float=finite_float,
            )
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ValueError("Invalid JSON metadata") from exc
        if not isinstance(metadata, dict):
            raise ValueError("Metadata must be a JSON object")
        return metadata

    @staticmethod
    def _integer(value, maximum, label):
        if type(value) is not int or not 0 <= value <= maximum:
            raise ValueError(f"Invalid {label}")

    @classmethod
    def _sizes(cls, encoded_size, original_size, codec):
        cls._integer(original_size, cls.MAX_BLOCK_SIZE, "original block size")
        cls._integer(encoded_size, cls.MAX_COMPRESSED_SIZE, "encoded block size")
        if codec not in cls._CODECS:
            raise ValueError(f"Unsupported wire codec: {codec!r}")
        if codec == "raw" and encoded_size != original_size:
            raise ValueError("Raw block size mismatch")
        if encoded_size < cls._MIN_ENCODED.get(codec, 0):
            raise ValueError(f"{codec.capitalize()} block is too short")

    @staticmethod
    def _read_exact(stream, size):
        result = bytearray()
        while len(result) < size:
            part = stream.read(size - len(result))
            if not isinstance(part, bytes) or not part:
                raise ValueError("Truncated ARCHON v2 archive")
            if len(part) > size - len(result):
                raise ValueError("Stream returned more bytes than requested")
            result.extend(part)
        return bytes(result)

    @staticmethod
    def _write_all(stream, data):
        view = memoryview(data)
        while view:
            written = stream.write(view)
            if type(written) is not int or not 0 < written <= len(view):
                raise OSError("Failed to write ARCHON archive")
            view = view[written:]

    @staticmethod
    def _feed(parser, stream):
        """Drive a sans-I/O parser from a blocking stream with exact reads.

        Yields the parser's events and returns its result.
        """
        request = next(parser)
        while True:
            reply = None
            if type(request) is int:
                reply = ArchonContainer._read_exact(stream, request)
            else:
                yield request
            try:
                request = parser.send(reply)
            except StopIteration as stop:
                return stop.value

    @classmethod
    def _header_parser(cls):
        """Yield byte counts; return (metadata, exact header bytes)."""
        header = yield cls._HEADER.size
        magic, version, flags, size = cls._HEADER.unpack(header)
        if magic != cls.MAGIC or version != cls.VERSION:
            raise ValueError("Unsupported ARCHON format/version; only v2 is supported")
        if flags & ~cls.KNOWN_FLAGS:
            raise ValueError("Unsupported ARCHON v2 header flags")
        if size > cls.MAX_METADATA_SIZE:
            raise ValueError("Metadata exceeds 1 MiB")
        encoded = yield size
        checksum = yield 32
        if hashlib.sha256(header + encoded).digest() != checksum:
            raise ValueError("ARCHON header checksum mismatch")
        return cls._parse_metadata(encoded), header + encoded + checksum

    @classmethod
    def _read_header(cls, stream):
        try:
            next(cls._feed(cls._header_parser(), stream))
        except StopIteration as stop:
            return stop.value
        raise AssertionError("header parser yielded an event")

    @classmethod
    def read_metadata(cls, input_stream):
        """Read checked header metadata, restoring the seekable stream position.

        This does not validate the archive body. Exhaust iter_blocks for that.
        """
        position = input_stream.tell()
        try:
            return cls._read_header(input_stream)[0]
        finally:
            input_stream.seek(position)

    @classmethod
    def _header_flags(cls, header):
        return cls._HEADER.unpack_from(header)[2]

    @classmethod
    def _body_parser(cls, header, *, verify=True):
        """Records parser for the archive whose exact header bytes are ``header``."""
        chain = bool(cls._header_flags(header) & cls.DIGEST_CHAIN)
        return cls._records_parser(hashlib.sha256(header), len(header), chain=chain, verify=verify)

    @classmethod
    def _write_records(cls, stream, records, metadata, flags=0):
        encoder = _Encoder(metadata, chain=bool(flags & cls.DIGEST_CHAIN))
        cls._write_all(stream, encoder.header())
        for data, original_size, codec, block_id, pipeline_id, block_metadata, checksum in records:
            for part in encoder.block(data, original_size, codec, block_id,
                                      pipeline_id, block_metadata, checksum):
                cls._write_all(stream, part)
        for part in encoder.footer():
            cls._write_all(stream, part)
        return encoder.stats(), encoder.checksum

    @classmethod
    def write_stream(cls, output_stream, blocks, metadata, *, chain=False):
        """Write (encoded bytes, original size, 'raw'|'zlib'|'zstd'|'lzma') tuples incrementally.

        ``chain`` sets the DIGEST_CHAIN header flag. The caller owns
        output_stream and is responsible for atomic publication.
        """
        records = (
            (data, original_size, codec, index, 0, {}, None)
            for index, (data, original_size, codec) in enumerate(blocks)
        )
        flags = cls.DIGEST_CHAIN if chain else 0
        return cls._write_records(output_stream, records, metadata, flags)[0]

    @classmethod
    def _records_parser(cls, digest, archive_size, *, chain=False, verify=True):
        """Yield byte counts and (BlockInfo, payload) events up to a valid footer.

        Drivers send exactly the requested bytes for an int and None after an
        event. The caller must then reject any input after the footer.
        ``verify=False`` leaves the payload SHA-256 check to the caller, which
        must compare ``info.checksum`` before using the payload (e.g. in a
        worker thread); ``chain`` follows the DIGEST_CHAIN header flag.
        """
        count = original_total = 0
        while True:
            offset = archive_size
            marker = yield 4
            if marker == b"END2":
                footer = marker + (yield cls._FOOTER.size - 4)
                _, expected_count, expected_original, expected_size = cls._FOOTER.unpack(footer)
                checksum = yield 32
                digest.update(footer)
                if (
                    expected_count != count or expected_original != original_total
                    or expected_size != archive_size + cls.FOOTER_SIZE
                    or digest.digest() != checksum
                ):
                    raise ValueError("ARCHON footer size/count/checksum mismatch")
                return {"original_size": original_total, "compressed_size": expected_size,
                        "block_count": count, "checksum": checksum}
            if marker != b"BLK2":
                raise ValueError("Invalid ARCHON block marker")
            frame = marker + (yield cls._BLOCK.size - 4)
            _, block_id, codec_id, pipeline_id, original_size, encoded_size, metadata_size, checksum = cls._BLOCK.unpack(frame)
            if frame[13:16] != b"\x00\x00\x00":
                raise ValueError("Unsupported block flags")
            codec = cls._CODEC_NAMES.get(codec_id)
            if codec is None:
                raise ValueError("Unsupported ARCHON wire codec")
            cls._sizes(encoded_size, original_size, codec)
            if metadata_size > cls.MAX_METADATA_SIZE:
                raise ValueError("Block metadata exceeds 1 MiB")
            encoded_metadata = yield metadata_size
            metadata = cls._parse_metadata(encoded_metadata)
            data = yield encoded_size
            if verify and hashlib.sha256(data).digest() != checksum:
                raise ValueError("ARCHON block checksum mismatch")
            digest.update(frame)
            digest.update(encoded_metadata)
            if not chain:
                digest.update(data)
            archive_size += len(frame) + metadata_size + encoded_size
            count += 1
            original_total += original_size
            yield BlockInfo(
                offset, encoded_size, original_size,
                BlockFlags.CHECKSUMMED | (BlockFlags.COMPRESSED if codec != "raw" else 0),
                checksum, pipeline_id, metadata=metadata, codec=codec, block_id=block_id,
            ), data

    @classmethod
    def _iter_records(cls, stream, header, *, verify=True):
        """Drive the body parser of ``header`` from ``stream``; reject trailing bytes."""
        summary = yield from cls._feed(cls._body_parser(header, verify=verify), stream)
        if stream.read(1) != b"":
            raise ValueError("Trailing bytes after ARCHON footer")
        return summary

    @classmethod
    def iter_blocks(cls, input_stream):
        """Yield checked blocks without accumulating an archive-sized index.

        Full integrity, footer and EOF are validated only on exhaustion. Callers
        must not publish output before exhausting this iterator successfully.
        """
        _, header = cls._read_header(input_stream)
        for info, data in cls._iter_records(input_stream, header):
            yield data, info.original_size, info.codec

    def set_metadata(self, metadata):
        self._metadata_bytes(metadata)
        self.metadata = metadata.copy()
        self.checksum = self.global_checksum = b""
        self._state_checksum = b""

    def add_block(self, compressed_data, block_id, original_size, pipeline_id=0, metadata=None):
        metadata = {} if metadata is None else metadata
        self._metadata_bytes(metadata)
        metadata = metadata.copy()
        codec = metadata.get("codec", "zlib")
        if not isinstance(compressed_data, bytes):
            raise ValueError("Encoded block must be bytes")
        self._sizes(len(compressed_data), original_size, codec)
        self._integer(block_id, (1 << 64) - 1, "block ID")
        self._integer(pipeline_id, (1 << 32) - 1, "pipeline ID")
        self.blocks.append(BlockInfo(
            0, len(compressed_data), original_size,
            BlockFlags.CHECKSUMMED | (BlockFlags.COMPRESSED if codec != "raw" else 0),
            hashlib.sha256(compressed_data).digest(), pipeline_id,
            metadata=metadata, codec=codec, block_id=block_id,
        ))
        self.block_data.append(compressed_data)
        self.checksum = self.global_checksum = b""
        self._state_checksum = b""

    def _records(self):
        if (self.version != self.VERSION or self.magic != self.MAGIC
                or type(self.flags) is not int or self.flags & ~self.KNOWN_FLAGS):
            raise ValueError("Unsupported ARCHON format/version/flags")
        if len(self.blocks) != len(self.block_data):
            raise ValueError("Block table/data length mismatch")
        for info, data in zip(self.blocks, self.block_data):
            if info.compressed_size != len(data):
                raise ValueError("Block compressed size mismatch")
            yield (
                data, info.original_size, info.codec, info.block_id,
                info.pipeline_id, info.metadata, info.checksum,
            )

    def serialize(self):
        output = io.BytesIO()
        _, checksum = self._write_records(output, self._records(), self.metadata, self.flags)
        self.checksum = self.global_checksum = checksum
        self._state_checksum = self._state_digest()
        return output.getvalue()

    def finalize(self):
        self.serialize()

    @classmethod
    def _load_stream(cls, stream):
        container = cls()
        container.metadata, header = cls._read_header(stream)
        container.flags = cls._header_flags(header)
        records = cls._iter_records(stream, header)
        try:
            while True:
                info, data = next(records)
                container.blocks.append(info)
                container.block_data.append(data)
        except StopIteration as stop:
            container.checksum = container.global_checksum = stop.value["checksum"]
        # JSON spelling/key order may differ from our serializer. Keep the wire
        # digest intact and compare subsequent mutations with the parsed state.
        container._state_checksum = container._state_digest()
        return container

    @classmethod
    def deserialize(cls, data):
        if not isinstance(data, bytes):
            raise ValueError("Archive must be bytes")
        return cls._load_stream(io.BytesIO(data))

    @classmethod
    def load_from_file(cls, filepath):
        with open(filepath, "rb") as stream:
            return cls._load_stream(stream)

    def save_to_file(self, filepath):
        """Validate first, then atomically replace using a sibling staging file."""
        data = self.serialize()
        self.deserialize(data)
        with atomic_binary_writer(filepath) as stream:
            self._write_all(stream, data)

    def _serialization_summary(self):
        class Counter:
            def write(self, data):
                return len(data)

        return self._write_records(Counter(), self._records(), self.metadata, self.flags)

    def get_compressed_size(self):
        return self._serialization_summary()[0]["compressed_size"]

    def get_block(self, block_index):
        return self.block_data[block_index] if 0 <= block_index < len(self.block_data) else None

    def _state_digest(self):
        """Fingerprint parsed state, independently of serialized metadata limits."""
        digest = hashlib.sha256()
        encoder = json.JSONEncoder(
            ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
        )

        def include(value):
            try:
                for fragment in encoder.iterencode(value):
                    digest.update(fragment.encode("utf-8"))
            except (TypeError, ValueError, OverflowError, RecursionError) as exc:
                raise ValueError("Invalid container state metadata") from exc
            digest.update(b"\x00")

        if not isinstance(self.metadata, dict):
            raise ValueError("Metadata must be a JSON object")
        include([self.magic.hex(), self.version, self.flags, self.metadata])
        for data, original_size, codec, block_id, pipeline_id, metadata, checksum in self._records():
            self._sizes(len(data), original_size, codec)
            self._integer(block_id, (1 << 64) - 1, "block ID")
            self._integer(pipeline_id, (1 << 32) - 1, "pipeline ID")
            if not isinstance(metadata, dict):
                raise ValueError("Block metadata must be a JSON object")
            include([
                len(data), original_size, codec, block_id,
                pipeline_id, metadata, checksum.hex(),
            ])
        return digest.digest()

    def validate_checksums(self) -> Tuple[bool, List[int]]:
        invalid = [
            index for index, (info, data) in enumerate(zip(self.blocks, self.block_data))
            if hashlib.sha256(data).digest() != info.checksum
        ]
        if len(self.blocks) != len(self.block_data):
            invalid.append(-1)
        if not invalid:
            try:
                checksum = self._state_digest()
                if self._state_checksum and checksum != self._state_checksum:
                    invalid.append(-1)
            except (ValueError, TypeError):
                invalid.append(-1)
        return not invalid, invalid

    def inspect(self):
        original = sum(block.original_size for block in self.blocks)
        compressed = self.get_compressed_size()
        return {
            "version": self.version,
            "block_count": len(self.blocks),
            "total_original_size": original,
            "total_compressed_size": compressed,
            "compression_ratio": compressed / max(1, original),
            "metadata_size": len(self._metadata_bytes(self.metadata)),
            "creation_time": self.creation_time,
            "flags": bin(self.flags),
            "global_checksum": self.global_checksum.hex(),
            "container_checksum": self.checksum.hex(),
            "metadata_keys": list(self.metadata),
            "blocks": [
                {
                    "index": index, "original_size": info.original_size,
                    "compressed_size": info.compressed_size,
                    "ratio": info.compressed_size / max(1, info.original_size),
                    "pipeline_id": info.pipeline_id, "flags": bin(info.flags),
                    "codec": info.codec,
                    "checksum_valid": hashlib.sha256(data).digest() == info.checksum,
                }
                for index, (info, data) in enumerate(zip(self.blocks, self.block_data))
            ],
        }

    def extract_metadata(self):
        return {
            "global": self.metadata,
            "blocks": [
                {
                    "index": index, "metadata": info.metadata,
                    "pipeline_id": info.pipeline_id,
                    "compression_ratio": info.compressed_size / max(1, info.original_size),
                }
                for index, info in enumerate(self.blocks)
            ],
        }


class _Encoder:
    """Sans-I/O v2 writer: header(), then block() per record, then footer().

    Each method validates before returning wire bytes, so nothing invalid is
    ever emitted. Large payloads are returned as separate parts (not copied).
    ``chain`` sets the DIGEST_CHAIN header flag: payloads, already bound by
    their frame checksum, are then not hashed again for the footer.
    """

    def __init__(self, metadata, *, chain=False):
        encoded = ArchonContainer._metadata_bytes(metadata)
        self.chain = bool(chain)
        flags = ArchonContainer.DIGEST_CHAIN if self.chain else 0
        header = ArchonContainer._HEADER.pack(
            ArchonContainer.MAGIC, ArchonContainer.VERSION, flags, len(encoded)) + encoded
        self._header = header + hashlib.sha256(header).digest()
        self._digest = hashlib.sha256()
        self.archive_size = self.count = self.original_size = 0
        self.checksum = None
        self._state = "header"

    def _emit(self, *parts):
        for part in parts:
            self._digest.update(part)
            self.archive_size += len(part)
        return parts

    def header(self):
        if self._state != "header":
            raise ValueError("ARCHON header already written")
        self._state = "blocks"
        return self._emit(self._header)[0]

    @staticmethod
    def frame(data, original_size, codec, block_id, pipeline_id=0, metadata=None,
              checksum=None, *, trusted=False):
        """Return a validated (frame header + metadata, data) pair for relay().

        ``trusted`` skips re-hashing ``data`` when ``checksum`` was computed by
        the caller (or verified by a parser) from these exact bytes.
        """
        C = ArchonContainer
        if not isinstance(data, bytes):
            raise ValueError("Encoded block must be bytes")
        C._sizes(len(data), original_size, codec)
        C._integer(block_id, (1 << 64) - 1, "block ID")
        C._integer(pipeline_id, (1 << 32) - 1, "pipeline ID")
        encoded = C._metadata_bytes({} if metadata is None else metadata)
        if trusted and isinstance(checksum, bytes) and len(checksum) == 32:
            actual_checksum = checksum
        else:
            actual_checksum = hashlib.sha256(data).digest()
            if checksum is not None and checksum != actual_checksum:
                raise ValueError("Block checksum mismatch")
        head = C._BLOCK.pack(
            b"BLK2", block_id, C._CODECS[codec], pipeline_id,
            original_size, len(data), len(encoded), actual_checksum,
        )
        return head + encoded, data

    def block(self, data, original_size, codec, block_id, pipeline_id=0,
              metadata=None, checksum=None, *, trusted=False):
        if self._state != "blocks":
            raise ValueError("ARCHON blocks must follow the header and precede the footer")
        return self.relay(self.frame(data, original_size, codec, block_id, pipeline_id,
                                     metadata, checksum, trusted=trusted), original_size)

    def relay(self, frame, original_size):
        """Append a frame built by frame(); the same frame may go to many encoders."""
        if self._state != "blocks":
            raise ValueError("ARCHON blocks must follow the header and precede the footer")
        C = ArchonContainer
        if self.chain:
            head, data = frame
            self._emit(head)
            self.archive_size += len(data)
            parts = frame
        else:
            parts = self._emit(*frame)
        self.count += 1
        self.original_size += original_size
        C._integer(self.count, (1 << 64) - 1, "block count")
        C._integer(self.original_size, (1 << 64) - 1, "archive original size")
        return parts

    def footer(self):
        if self._state != "blocks":
            raise ValueError("ARCHON footer must follow the header, exactly once")
        C = ArchonContainer
        total_size = self.archive_size + C.FOOTER_SIZE
        C._integer(total_size, (1 << 64) - 1, "archive size")
        footer = self._emit(C._FOOTER.pack(b"END2", self.count, self.original_size, total_size))[0]
        self.checksum = self._digest.digest()
        self.archive_size = total_size
        self._state = "done"
        return footer, self.checksum

    def stats(self):
        return {
            "original_size": self.original_size,
            "compressed_size": self.archive_size,
            "block_count": self.count,
        }
