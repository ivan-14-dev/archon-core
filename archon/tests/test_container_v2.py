"""Lossless codec and adversarial ARCHON v2 framing regressions."""

import hashlib
import io
import json
import os
from pathlib import Path
import struct
import unittest
from unittest.mock import patch
import uuid
import zlib

from archon.core.entropy_coder import EntropyCoder
from archon.format.container import ArchonContainer


class ShortReader(io.BytesIO):
    def read(self, size=-1):
        if size < 0:
            raise AssertionError("Streaming reads must have an explicit bound")
        return super().read(min(size, 7))


class ShortWriter(io.BytesIO):
    def write(self, data):
        return super().write(data[:7])


class TestEntropyCoderV2(unittest.TestCase):
    def setUp(self):
        self.coder = EntropyCoder()

    def test_round_trip_all_bytes_and_empty(self):
        for data in (b"", b"\x00", bytes(range(256)) * 10, os.urandom(4096), b"A" * 65536):
            for name in ("zlib", "raw", "ans", "range", "adaptive"):
                with self.subTest(size=len(data), coder=name):
                    encoded = self.coder.encode(data, {"coder": name})
                    self.assertEqual(self.coder.decode(encoded, len(data), {"coder": name}), data)
                    if name != "raw":
                        self.assertEqual(zlib.decompress(encoded), data)

    def test_default_is_standard_zlib(self):
        self.assertEqual(zlib.decompress(self.coder.encode(b"hello", {})), b"hello")

    def test_malformed_zlib_and_legacy_data_are_rejected(self):
        encoded = zlib.compress(b"hello")
        for invalid in (b"", b"hello", encoded[:-1], encoded + b"\x00", encoded + encoded):
            with self.subTest(data=invalid):
                for name in ("zlib", "ans", "range", "adaptive"):
                    with self.assertRaises(ValueError):
                        self.coder.decode(invalid, 5, {"coder": name})
        for size in (0, 4, 6, -1, True, 1.0, self.coder.MAX_BLOCK_SIZE + 1):
            with self.subTest(size=size), self.assertRaises(ValueError):
                self.coder.decode(encoded, size, {})

    def test_bounded_expansion(self):
        bomb = zlib.compress(b"A" * (self.coder.MAX_BLOCK_SIZE + 1))
        for size in (1, self.coder.MAX_BLOCK_SIZE):
            with self.subTest(size=size), self.assertRaises(ValueError):
                self.coder.decode(bomb, size, {})

    def test_limits_and_codec_names(self):
        for name in ("auto", "unknown", "gzip", None):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.coder.encode(b"", {"coder": name})
                with self.assertRaises(ValueError):
                    self.coder.decode(b"", 0, {"coder": name})
        for level in (10, -2, True, 2.5):
            with self.subTest(level=level), self.assertRaises(ValueError):
                self.coder.encode(b"hi", {"level": level})
        with self.assertRaises(ValueError):
            self.coder.decode(b"abc", 4, {"coder": "raw"})
        with self.assertRaises(ValueError):
            self.coder.encode(b"\x00" * (self.coder.MAX_BLOCK_SIZE + 1), {})
        with self.assertRaises(ValueError):
            self.coder.decode(b"\x00" * (self.coder.MAX_COMPRESSED_SIZE + 1), 0, {})

    def test_stats_label_real_codec(self):
        self.coder.encode(b"hi", {"coder": "ans"})
        stats = self.coder.get_performance_stats()
        self.assertEqual(stats["zlib_usage"], 2)
        self.assertEqual(stats["ans_usage"], 0)
        self.coder.reset_stats()
        self.assertEqual(self.coder.get_performance_stats()["total_symbols"], 0)


class TestContainerV2(unittest.TestCase):
    def setUp(self):
        self.container = ArchonContainer()
        self.container.set_metadata({"name": "café.bin", "nested": {"values": [1, True, None]}})
        self.container.add_block(zlib.compress(b"hello" * 100), 17, 500, 3, {"kind": "text"})
        self.container.add_block(b"\x00\xff", 91, 2, metadata={"codec": "raw"})
        self.archive = self.container.serialize()
        self.metadata_size = struct.unpack_from("<I", self.archive, 12)[0]
        self.block_offset = ArchonContainer.HEADER_SIZE + self.metadata_size

    @staticmethod
    def resign_archive(data):
        data[-32:] = hashlib.sha256(data[:-32]).digest()
        return bytes(data)

    def test_common_api_round_trip_and_exact_stable_lengths(self):
        self.container.finalize()
        self.assertEqual(self.container.serialize(), self.archive)
        loaded = ArchonContainer.deserialize(self.archive)
        self.assertEqual(loaded.version, 2)
        self.assertEqual(loaded.metadata, self.container.metadata)
        self.assertEqual(loaded.blocks[0].block_id, 17)
        self.assertEqual(loaded.blocks[0].pipeline_id, 3)
        self.assertEqual(loaded.blocks[0].metadata, {"kind": "text"})
        self.assertEqual(loaded.blocks[1].codec, "raw")
        self.assertEqual(loaded.get_block(1), b"\x00\xff")
        self.assertIsNone(loaded.get_block(-1))
        self.assertIsNone(loaded.get_block(2))
        self.assertEqual(loaded.validate_checksums(), (True, []))
        self.assertEqual(loaded.serialize(), self.archive)
        self.assertEqual(loaded.get_compressed_size(), len(self.archive))
        self.assertEqual(loaded.inspect()["total_compressed_size"], len(self.archive))
        self.assertEqual(loaded.inspect()["total_original_size"], 502)
        self.assertEqual(loaded.extract_metadata()["global"], loaded.metadata)

    def test_empty_archives_and_empty_blocks(self):
        for blocks in ([], [(b"", 0, "raw")], [(zlib.compress(b""), 0, "zlib")]):
            with self.subTest(blocks=blocks):
                output = io.BytesIO()
                stats = ArchonContainer.write_stream(output, iter(blocks), {})
                data = output.getvalue()
                self.assertEqual(stats, {
                    "original_size": 0, "compressed_size": len(data), "block_count": len(blocks),
                })
                self.assertEqual(list(ArchonContainer.iter_blocks(io.BytesIO(data))), blocks)
                self.assertEqual(ArchonContainer.deserialize(data).get_compressed_size(), len(data))

    def test_streaming_short_io_and_header_metadata_position(self):
        blocks = [(zlib.compress(b"hello"), 5, "zlib"), (b"raw", 3, "raw")]
        output = ShortWriter()
        stats = ArchonContainer.write_stream(output, (block for block in blocks), {"hello": "world"})
        stream = ShortReader(output.getvalue())
        self.assertEqual(ArchonContainer.read_metadata(stream), {"hello": "world"})
        self.assertEqual(stream.tell(), 0)
        self.assertEqual(list(ArchonContainer.iter_blocks(stream)), blocks)
        self.assertEqual(stats["original_size"], 8)
        self.assertEqual(stats["compressed_size"], len(output.getvalue()))
        self.assertEqual(stats["block_count"], 2)

    def test_streaming_is_lazy_and_footer_checked_on_exhaustion(self):
        stream = io.BytesIO(self.archive[:-1])
        blocks = ArchonContainer.iter_blocks(stream)
        self.assertEqual(next(blocks)[1], 500)
        self.assertLess(stream.tell(), len(self.archive) - ArchonContainer.FOOTER_SIZE)
        self.assertEqual(next(blocks), (b"\x00\xff", 2, "raw"))
        with self.assertRaises(ValueError):
            next(blocks)

    def test_every_truncation_and_single_byte_tampering_is_rejected(self):
        for length in range(len(self.archive)):
            with self.subTest(length=length), self.assertRaises(ValueError):
                ArchonContainer.deserialize(self.archive[:length])
        for offset in range(len(self.archive)):
            damaged = bytearray(self.archive)
            damaged[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                ArchonContainer.deserialize(bytes(damaged))

    def test_trailing_data_and_legacy_versions_rejected(self):
        for suffix in (b"\x00", b"junk", self.archive):
            with self.subTest(suffix=suffix[:10]), self.assertRaises(ValueError):
                list(ArchonContainer.iter_blocks(io.BytesIO(self.archive + suffix)))
        for magic in (b"ARCHON\x00\x01", b"ARCHON\x00\x00", b"NOTARCHN"):
            data = magic + self.archive[8:]
            with self.subTest(magic=magic), self.assertRaisesRegex(ValueError, "version"):
                ArchonContainer.deserialize(data)
        data = bytearray(self.archive)
        struct.pack_into("<H", data, 8, 3)
        with self.assertRaisesRegex(ValueError, "version"):
            ArchonContainer.deserialize(bytes(data))

    def test_frame_limits_rejected_before_payload_reads(self):
        # Field offsets inside <4sQB3xIIII32s.
        for offset, value, message in (
            (20, ArchonContainer.MAX_BLOCK_SIZE + 1, "original"),
            (24, ArchonContainer.MAX_COMPRESSED_SIZE + 1, "encoded"),
            (28, ArchonContainer.MAX_METADATA_SIZE + 1, "metadata"),
        ):
            damaged = bytearray(self.archive)
            struct.pack_into("<I", damaged, self.block_offset + offset, value)
            with self.subTest(field=offset), self.assertRaisesRegex(ValueError, message):
                list(ArchonContainer.iter_blocks(ShortReader(bytes(damaged))))
        for offset, value in ((12, 9), (13, 1)):
            damaged = bytearray(self.archive)
            damaged[self.block_offset + offset] = value
            with self.subTest(field=offset), self.assertRaises(ValueError):
                ArchonContainer.deserialize(self.resign_archive(damaged))

    def test_header_limits_and_flags(self):
        for offset, fmt, value in (
            (12, "<I", ArchonContainer.MAX_METADATA_SIZE + 1),
            (10, "<H", 1),
        ):
            damaged = bytearray(self.archive)
            struct.pack_into(fmt, damaged, offset, value)
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                ArchonContainer.deserialize(bytes(damaged))

    def test_recomputed_checksums_do_not_hide_bad_footer_counts(self):
        for offset in (4, 12, 20):
            damaged = bytearray(self.archive)
            damaged[-ArchonContainer.FOOTER_SIZE + offset] ^= 1
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                ArchonContainer.deserialize(self.resign_archive(damaged))

    def test_raw_size_mismatch_is_rejected(self):
        data = bytearray(self.archive)
        loaded = ArchonContainer.deserialize(self.archive)
        struct.pack_into("<I", data, loaded.blocks[1].offset + 20, 1)
        with self.assertRaisesRegex(ValueError, "Raw block"):
            ArchonContainer.deserialize(self.resign_archive(data))

    def test_header_metadata_must_be_strict_json_object(self):
        for metadata in (b"[]", b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e999}', b"{", b"\xff"):
            header = ArchonContainer._HEADER.pack(ArchonContainer.MAGIC, 2, 0, len(metadata))
            raw_header = header + metadata
            raw_header += hashlib.sha256(raw_header).digest()
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                ArchonContainer.read_metadata(io.BytesIO(raw_header))

    def test_metadata_validation_never_silently_discards_data(self):
        for metadata in ([], {"a": object()}, {"a": float("nan")}, {"a": "x" * ArchonContainer.MAX_METADATA_SIZE}):
            with self.subTest(kind=type(metadata)), self.assertRaises(ValueError):
                self.container.set_metadata(metadata)

    def test_object_checksum_validation_detects_data_and_metadata_changes(self):
        loaded = ArchonContainer.deserialize(self.archive)
        loaded.block_data[0] = b"damaged"
        self.assertEqual(loaded.validate_checksums(), (False, [0]))
        loaded = ArchonContainer.deserialize(self.archive)
        loaded.metadata["name"] = "changed"
        self.assertEqual(loaded.validate_checksums(), (False, [-1]))

    def test_numeric_metadata_keys_do_not_change_checksum_validity(self):
        container = ArchonContainer()
        container.set_metadata({2: "two", 10: "ten"})
        container.add_block(zlib.compress(b"hello"), 0, 5, metadata={2: "two", 10: "ten"})
        encoded = container.serialize()
        self.assertEqual(container.validate_checksums(), (True, []))
        loaded = ArchonContainer.deserialize(encoded)
        self.assertEqual(loaded.metadata, {"2": "two", "10": "ten"})
        self.assertEqual(loaded.blocks[0].metadata, {"2": "two", "10": "ten"})
        self.assertEqual(loaded.validate_checksums(), (True, []))
        self.assertEqual(loaded.checksum, encoded[-32:])
        self.assertEqual(loaded.global_checksum, encoded[-32:])
        loaded.blocks[0].metadata["2"] = "changed"
        self.assertEqual(loaded.validate_checksums(), (False, [-1]))
        loaded = ArchonContainer.deserialize(encoded)
        loaded.metadata["2"] = "changed"
        self.assertEqual(loaded.validate_checksums(), (False, [-1]))

    def test_noncanonical_wire_json_has_independent_mutation_snapshot(self):
        metadata = json.dumps(self.container.metadata, indent=2, ensure_ascii=True).encode()
        header = ArchonContainer._HEADER.pack(ArchonContainer.MAGIC, 2, 0, len(metadata))
        header += metadata
        header += hashlib.sha256(header).digest()
        frame = bytearray(self.archive[self.block_offset:self.block_offset + ArchonContainer.BLOCK_HEADER_SIZE])
        _, _, _, _, _, encoded_size, metadata_size, _ = ArchonContainer._BLOCK.unpack(frame)
        block_metadata = b'{ "kind" : "text" }'
        struct.pack_into("<I", frame, 28, len(block_metadata))
        payload_start = self.block_offset + len(frame) + metadata_size
        payload = self.archive[payload_start:payload_start + encoded_size]
        remaining_blocks = self.archive[payload_start + encoded_size:-ArchonContainer.FOOTER_SIZE]
        body = bytes(frame) + block_metadata + payload + remaining_blocks
        footer = ArchonContainer._FOOTER.pack(
            b"END2", 2, 502, len(header) + len(body) + ArchonContainer.FOOTER_SIZE,
        )
        encoded = header + body + footer
        encoded += hashlib.sha256(encoded).digest()
        loaded = ArchonContainer.deserialize(encoded)
        self.assertEqual(loaded.metadata, self.container.metadata)
        self.assertEqual(loaded.blocks[0].metadata, {"kind": "text"})
        self.assertEqual(loaded.validate_checksums(), (True, []))
        self.assertEqual(loaded.checksum, encoded[-32:])
        self.assertEqual(loaded.global_checksum, encoded[-32:])
        self.assertNotEqual(loaded.checksum, loaded._state_checksum)
        loaded.metadata["nested"]["values"].append(2)
        self.assertEqual(loaded.validate_checksums(), (False, [-1]))
        loaded = ArchonContainer.deserialize(encoded)
        loaded.blocks[0].metadata["kind"] = "changed"
        self.assertEqual(loaded.validate_checksums(), (False, [-1]))
        loaded = ArchonContainer.deserialize(encoded)
        canonical = loaded.serialize()
        self.assertEqual(loaded.validate_checksums(), (True, []))
        self.assertEqual(loaded.checksum, canonical[-32:])

    def test_metadata_expansion_does_not_apply_writer_limits_to_parsed_state(self):
        expanded = b'{"values":[' + b"1e9," * 99999 + b"1e9]}"
        self.assertLess(len(expanded), ArchonContainer.MAX_METADATA_SIZE)
        self.assertGreater(
            len(json.dumps(json.loads(expanded), separators=(",", ":")).encode()),
            ArchonContainer.MAX_METADATA_SIZE,
        )
        for location in ("header", "block"):
            with self.subTest(location=location):
                header_metadata = expanded if location == "header" else b"{}"
                block_metadata = expanded if location == "block" else b"{}"
                header = ArchonContainer._HEADER.pack(
                    ArchonContainer.MAGIC, 2, 0, len(header_metadata),
                ) + header_metadata
                header += hashlib.sha256(header).digest()
                frame = ArchonContainer._BLOCK.pack(
                    b"BLK2", 0, 0, 0, 1, 1, len(block_metadata),
                    hashlib.sha256(b"X").digest(),
                )
                body = frame + block_metadata + b"X"
                footer = ArchonContainer._FOOTER.pack(
                    b"END2", 1, 1, len(header) + len(body) + ArchonContainer.FOOTER_SIZE,
                )
                encoded = header + body + footer
                encoded += hashlib.sha256(encoded).digest()
                with patch.object(ArchonContainer, "_write_records", side_effect=AssertionError(
                    "Parsed-state validation must not invoke the wire serializer",
                )):
                    loaded = ArchonContainer.deserialize(encoded)
                    self.assertEqual(loaded.validate_checksums(), (True, []))
                self.assertEqual(loaded.checksum, encoded[-32:])
                self.assertEqual(loaded.global_checksum, encoded[-32:])
                self.assertEqual(list(ArchonContainer.iter_blocks(io.BytesIO(encoded))), [(b"X", 1, "raw")])
                with self.assertRaisesRegex(ValueError, "Metadata exceeds"):
                    loaded.serialize()
                metadata = loaded.metadata if location == "header" else loaded.blocks[0].metadata
                self.assertEqual(len(metadata["values"]), 100000)
                metadata["values"][0] = 2.0
                self.assertEqual(loaded.validate_checksums(), (False, [-1]))

    def test_invalid_write_sizes_codecs_and_block_tables(self):
        for block in (
            (b"", -1, "raw"), (b"", True, "raw"),
            (b"a", 0, "raw"), (b"", 0, "ans"),
            (b"", ArchonContainer.MAX_BLOCK_SIZE + 1, "zlib"),
        ):
            with self.subTest(block=block), self.assertRaises(ValueError):
                ArchonContainer.write_stream(io.BytesIO(), [block], {})
        self.container.block_data.pop()
        with self.assertRaises(ValueError):
            self.container.serialize()

    def test_atomic_save_load_and_validation_failure_preserves_destination(self):
        destination = Path.cwd() / (".container-v2-test-" + uuid.uuid4().hex)
        try:
            destination.write_bytes(b"existing")
            self.container.save_to_file(destination)
            self.assertEqual(destination.read_bytes(), self.archive)
            self.assertEqual(ArchonContainer.load_from_file(destination).serialize(), self.archive)
            self.container.block_data[0] = b"corrupted"
            with self.assertRaises(ValueError):
                self.container.save_to_file(destination)
            self.assertEqual(destination.read_bytes(), self.archive)
        finally:
            destination.unlink(missing_ok=True)

    def test_failed_atomic_replace_cleans_staging_and_preserves_destination(self):
        destination = Path.cwd() / (".container-v2-test-" + uuid.uuid4().hex)
        created = []

        def fail_replace(source, target):
            created.append(source)
            raise OSError("simulated replace failure")

        try:
            destination.write_bytes(b"existing")
            with patch("archon.utils.file_io.os.replace", side_effect=fail_replace):
                with self.assertRaises(OSError):
                    self.container.save_to_file(destination)
            self.assertEqual(destination.read_bytes(), b"existing")
            self.assertEqual(len(created), 1)
            self.assertFalse(Path(created[0]).exists())
        finally:
            destination.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
