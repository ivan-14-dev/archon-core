"""Frozen wire vectors built independently of ARCHON's writer.

These fixtures must not be regenerated when the implementation changes.
"""

import hashlib
import io
from pathlib import Path
import struct
import unittest
import zlib

from archon.core.archon_core import ArchonEngine
from archon.core.entropy_coder import ZSTD_AVAILABLE
from archon.format.container import ArchonContainer


FIXTURES = Path(__file__).parent / "fixtures"
VECTORS = {
    "empty": (b"", "e527ea1b709765a54df190912b8a07d93deba67270b07ef0217fc3ec756339ff"),
    "raw": (b"ARCHON v2\n\x00\xff", "e621b506dae2518338161a6a202935d92c2220f7eb0c71eebc5594eae5678010"),
    "mixed": (b"hello " * 16 + bytes(range(16)),
              "6c40ee4657c8f0cce4a26a021439bab698ac5dd40b1d84ab5c8617cfcc7831f1"),
}


def _unzstd(payload, size):
    try:
        from compression import zstd
    except ImportError:
        from backports import zstd
    decoder = zstd.ZstdDecompressor()
    block = decoder.decompress(payload, max_length=size + 1)
    if not decoder.eof or decoder.unused_data:
        raise ValueError("bad zstd frame")
    return block


def independent_decode(data):
    """Small reference reader: literal wire formats, no production constants."""
    magic, version, flags, metadata_size = struct.unpack_from("<8sHHI", data)
    if (magic, version) != (b"ARCHON\x00\x02", 2) or flags not in (0, 1):
        raise ValueError("bad header")
    position = 16 + metadata_size
    if hashlib.sha256(data[:position]).digest() != data[position:position + 32]:
        raise ValueError("bad header checksum")
    position += 32
    # Flag 1 (digest chain): the archive checksum skips the payloads, which
    # their block checksums already cover.
    digest = hashlib.sha256(data[:position])
    restored = bytearray()
    count = 0
    while data[position:position + 4] == b"BLK2":
        _, _, codec, _, original, encoded, metadata_size, checksum = struct.unpack_from(
            "<4sQB3xIIII32s", data, position,
        )
        digest.update(data[position:position + 64 + metadata_size])
        position += 64 + metadata_size
        payload = data[position:position + encoded]
        if not flags & 1:
            digest.update(payload)
        position += encoded
        if hashlib.sha256(payload).digest() != checksum:
            raise ValueError("bad payload checksum")
        if codec == 0:
            block = payload
        elif codec == 1:
            block = zlib.decompress(payload)
        elif codec == 2:
            block = _unzstd(payload, original)
        else:
            raise ValueError("unsupported codec")
        if len(block) != original:
            raise ValueError("bad block size")
        restored.extend(block)
        count += 1
    marker, block_count, original_size, archive_size = struct.unpack_from("<4sQQQ", data, position)
    if (marker, block_count, original_size, archive_size) != (
        b"END2", count, len(restored), len(data),
    ):
        raise ValueError("bad footer")
    digest.update(data[position:position + 28])
    if position + 60 != len(data) or digest.digest() != data[-32:]:
        raise ValueError("bad archive checksum")
    return bytes(restored)


class FormatReferenceTests(unittest.TestCase):
    def test_frozen_vectors_remain_readable(self):
        for name, (plain, checksum) in VECTORS.items():
            with self.subTest(vector=name):
                wire = bytes.fromhex((FIXTURES / f"v2-{name}.hex").read_text("ascii"))
                self.assertEqual(hashlib.sha256(wire).hexdigest(), checksum)
                self.assertEqual(independent_decode(wire), plain)
                self.assertEqual(ArchonEngine().decompress(wire), plain)
                container = ArchonContainer.deserialize(wire)
                self.assertEqual(container.validate_checksums(), (True, []))
                self.assertEqual(container.serialize(), wire)
                self.assertEqual(container.get_compressed_size(), len(wire))

    def test_current_writer_matches_independent_reader(self):
        for codec in ("zlib", "zstd") if ZSTD_AVAILABLE else ("zlib",):
            for plain in (b"", b"hello" * 100, bytes(range(256)) * 100):
                with self.subTest(codec=codec, size=len(plain)):
                    engine = ArchonEngine({"block_size": 513, "codec": codec})
                    output = io.BytesIO()
                    engine.compress_stream(io.BytesIO(plain), output)
                    wire = output.getvalue()
                    self.assertEqual(wire[10:12], b"\x01\x00")
                    self.assertEqual(independent_decode(wire), plain)


if __name__ == "__main__":
    unittest.main()
