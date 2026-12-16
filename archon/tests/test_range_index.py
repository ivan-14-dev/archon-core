"""Selected verification is explicit and does not promise unread integrity."""

import builtins
import hashlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zlib

from archon.api.streaming_api import ArchonStreamingAPI, stream_file
from archon.core.resource_limits import ResourceLimits
from archon.format.container import ArchonContainer as Container
from archon.format import range_index as index


class TestRangeIndex(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=".", prefix=".archon-index-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.archive = self.root / "data.archon"
        self.sidecar = self.root / "data.aidx"
        self.parts = [b"raw bytes", b"z" * 513, bytes(range(256)) * 4, b"tail"]
        self.make_archive()

    def make_archive(self, parts=None):
        parts = self.parts if parts is None else parts
        with self.archive.open("wb") as output:
            Container.write_stream(
                output,
                ((zlib.compress(data) if i % 2 else data, len(data),
                  "zlib" if i % 2 else "raw") for i, data in enumerate(parts)),
                {"test": "range"},
            )
        index.build_index(self.archive, self.sidecar)

    def read(self, start=0, end=None, **kwargs):
        return b"".join(index.stream_range(self.archive, self.sidecar, start, end, **kwargs))

    def entries(self):
        encoded = self.sidecar.read_bytes()
        return [
            index._ENTRY.unpack_from(encoded, position)
            for position in range(index._HEADER.size, len(encoded) - 32, index._ENTRY.size)
        ]

    def rewrite_index(self, field, value, entry=0):
        encoded = bytearray(self.sidecar.read_bytes())
        offset = index._HEADER.size + entry * index._ENTRY.size
        fields = list(index._ENTRY.unpack_from(encoded, offset))
        fields[field] = value
        index._ENTRY.pack_into(encoded, offset, *fields)
        encoded[-32:] = hashlib.sha256(encoded[:-32]).digest()
        self.sidecar.write_bytes(encoded)

    def damage_archive(self, offset):
        data = bytearray(self.archive.read_bytes())
        data[offset] ^= 1
        self.archive.write_bytes(data)

    def test_mixed_codecs_boundaries_chunks_and_api(self):
        data = b"".join(self.parts)
        for start, end in (
            (0, None), (0, 0), (0, 1), (8, 10), (9, 522), (522, 1546),
            (9, 9), (10000, None), (1544, 10000), (None, 7),
        ):
            with self.subTest(start=start, end=end):
                chunks = list(index.stream_range(self.archive, self.sidecar, start, end, 7))
                self.assertEqual(b"".join(chunks), data[start:end])
                self.assertTrue(all(0 < len(chunk) <= 7 for chunk in chunks))
                for reader in (stream_file, ArchonStreamingAPI().stream_file):
                    self.assertEqual(
                        b"".join(reader(self.archive, start, end, 7,
                                        verification="selected", index_path=self.sidecar)),
                        data[start:end],
                    )

    def test_empty_archive_and_zero_sized_blocks(self):
        for parts in ([], [b""], [b"", b"", b"data", b""]):
            self.make_archive(parts)
            self.assertEqual(self.read(), b"".join(parts))
            self.assertEqual(self.read(0, 0), b"")

    def test_boost_lzma_blocks(self):
        import archon

        data = b"".join(b"%06d,boost,%d\n" % (i, i * 7919 % 1000) for i in range(30000))
        self.archive.write_bytes(archon.compress(data, "boost", block_size=64 * 1024))
        index.build_index(self.archive, self.sidecar)
        codecs = {entry[5] for entry in self.entries()}
        self.assertEqual(codecs, {Container._CODECS["lzma"]})
        for start, end in ((0, None), (65530, 65540), (100000, 300000), (len(data) - 3, None)):
            with self.subTest(start=start, end=end):
                self.assertEqual(self.read(start, end), data[start:end])

    def test_memory_index_is_reusable_and_detects_replaced_archive(self):
        before = sorted(self.root.iterdir())
        loaded = index.build_memory_index(self.archive)
        self.assertEqual(sorted(self.root.iterdir()), before)
        self.assertEqual(loaded.block_count, len(self.parts))
        self.assertEqual(loaded.etag, index.load_index(self.sidecar).etag)
        data = b"".join(self.parts)
        for start, end in ((0, None), (5, 600), (len(data) - 3, None), (len(data), None)):
            selected = b"".join(index.stream_range(self.archive, loaded, start, end, 7))
            self.assertEqual(selected, data[start:end])
        self.make_archive([b"other"])
        with self.assertRaisesRegex(ValueError, "Stale range index"):
            b"".join(index.stream_range(self.archive, loaded))
        self.assertNotEqual(index.build_memory_index(self.archive).etag, loaded.etag)

    def test_default_sidecar_and_stats_preserve_archive_bytes(self):
        original = self.archive.read_bytes()
        stats = index.build_index(self.archive)
        sidecar = Path(str(self.archive) + ".aidx")
        self.assertEqual(stats, {
            "index_path": str(sidecar), "archive_bytes": len(original),
            "original_bytes": sum(map(len, self.parts)), "blocks": 4,
            "index_bytes": sidecar.stat().st_size,
        })
        self.assertEqual(self.archive.read_bytes(), original)
        self.assertEqual(sidecar.read_bytes(), self.sidecar.read_bytes())

    def test_invalid_arguments_and_selected_requires_index(self):
        for start, end, block_size in (
            (-1, None, 1), (2, 1, 1), (True, None, 1), (0, False, 1),
            (0, None, 0), (0, None, True), (0, None, 2**30),
        ):
            with self.subTest(start=start, end=end, block_size=block_size):
                with self.assertRaises(ValueError):
                    list(index.stream_range(self.archive, self.sidecar, start, end, block_size))
        with self.assertRaises(ValueError):
            list(stream_file(self.archive, verification="selected"))
        with self.assertRaises(ValueError):
            list(stream_file(self.archive, verification="invalid", index_path=self.sidecar))

    def test_partial_read_only_reads_header_footer_and_selected_block(self):
        self.make_archive([b"x" * 100000, b"y" * 100000, b"z" * 100000])
        entry = self.entries()[1]
        reads = []
        original_open = builtins.open

        class CountingReader:
            def __init__(self, source):
                self.source = source

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.source.close()

            def __getattr__(self, name):
                return getattr(self.source, name)

            def read(self, size=-1):
                offset = self.source.tell()
                data = self.source.read(size)
                reads.append((offset, len(data)))
                return data

        def open_counted(path, *args, **kwargs):
            source = original_open(path, *args, **kwargs)
            return CountingReader(source) if Path(path) == self.archive else source

        with patch.object(index, "open", side_effect=open_counted, create=True):
            self.assertEqual(self.read(100001, 100005), b"yyyy")
        header_size = self.entries()[0][1]
        selected_size = Container.BLOCK_HEADER_SIZE + entry[3] + entry[4]
        self.assertEqual(sum(size for _, size in reads),
                         header_size + Container.FOOTER_SIZE + selected_size)
        self.assertLess(sum(size for _, size in reads), self.archive.stat().st_size // 100)
        allowed = [(0, header_size), (entry[1], entry[1] + selected_size),
                   (self.archive.stat().st_size - Container.FOOTER_SIZE,
                    self.archive.stat().st_size)]
        self.assertTrue(all(any(left <= offset and offset + size <= right
                                for left, right in allowed) for offset, size in reads))

    def test_unread_damage_passes_selected_but_fails_default_full(self):
        entry = self.entries()[2]
        self.damage_archive(entry[1] + Container.BLOCK_HEADER_SIZE + entry[4])
        self.assertEqual(self.read(0, 3), b"raw")
        for end in (0, 3, None):
            with self.assertRaises(ValueError):
                list(stream_file(self.archive, 0, end, index_path=self.sidecar))
        with self.assertRaises(ValueError):
            self.read(entry[0], entry[0] + 1)

    def test_selected_actual_frame_metadata_payload_and_footer_tampering(self):
        original = self.archive.read_bytes()
        entry = self.entries()[1]
        for offset in (
            entry[1], entry[1] + 13, entry[1] + 16,
            entry[1] + Container.BLOCK_HEADER_SIZE,
            entry[1] + Container.BLOCK_HEADER_SIZE + entry[4],
            len(original) - 1, len(original) - Container.FOOTER_SIZE,
        ):
            with self.subTest(offset=offset):
                self.archive.write_bytes(original)
                self.damage_archive(offset)
                with self.assertRaises(ValueError):
                    self.read(9, 10)

    def test_stale_header_footer_size_and_empty_ranges(self):
        original = self.archive.read_bytes()
        changed_header = bytearray(original)
        header_size = self.entries()[0][1]
        changed_header[Container._HEADER.size + 9] ^= 1
        changed_header[header_size - 32:header_size] = hashlib.sha256(
            changed_header[:header_size - 32]).digest()
        footer_changed = bytearray(original)
        footer_changed[-1] ^= 1
        for changed in (bytes(changed_header), bytes(footer_changed), original[:-1], original + b"x"):
            self.archive.write_bytes(changed)
            for start, end in ((0, 0), (10000, None), (0, 1)):
                with self.assertRaises(ValueError):
                    self.read(start, end)

    def test_index_checksum_version_count_padding_and_truncation(self):
        original = self.sidecar.read_bytes()
        changed = bytearray(original)
        changed[index._HEADER.size] ^= 1
        cases = [bytes(changed), original[:-1], original + b"x", b""]
        for position in (0, 8, 36, index._HEADER.size + 29):
            changed = bytearray(original)
            changed[position] ^= 1
            changed[-32:] = hashlib.sha256(changed[:-32]).digest()
            cases.append(bytes(changed))
        for changed in cases:
            self.sidecar.write_bytes(changed)
            with self.assertRaises(ValueError):
                self.read(0, 0)

    def test_rechecks_all_index_offsets_sizes_codecs_even_when_unselected(self):
        original = self.sidecar.read_bytes()
        entry = self.entries()[2]
        for field, value in (
            (0, entry[0] - 1), (0, 2**64 - 1), (1, entry[1] + 1),
            (1, 2**64 - 1), (2, Container.MAX_BLOCK_SIZE + 1),
            (3, Container.MAX_COMPRESSED_SIZE + 1), (3, entry[3] - 1),
            (4, Container.MAX_METADATA_SIZE + 1), (5, 4), (5, 255),
        ):
            with self.subTest(field=field, value=value):
                self.sidecar.write_bytes(original)
                self.rewrite_index(field, value, entry=2)
                with self.assertRaises(ValueError):
                    self.read(0, 0)

    def test_recomputed_index_checksum_still_checks_selected_bindings(self):
        original = self.sidecar.read_bytes()
        for field in (6, 7, 8):
            self.sidecar.write_bytes(original)
            self.rewrite_index(field, b"\0" * 32)
            with self.assertRaises(ValueError):
                self.read(0, 1)

    def test_plausible_forged_index_fields_must_match_selected_frame(self):
        original = self.sidecar.read_bytes()
        self.rewrite_index(5, 1)
        with self.assertRaisesRegex(ValueError, "frame mismatch"):
            self.read(0, 1)
        self.sidecar.write_bytes(original)
        entry = self.entries()[1]
        self.rewrite_index(3, entry[3] - 1, entry=1)
        self.rewrite_index(4, entry[4] + 1, entry=1)
        with self.assertRaisesRegex(ValueError, "frame mismatch"):
            self.read(9, 10)

    def test_build_checks_footer_and_decodes_unselected_blocks(self):
        sidecar = self.sidecar.read_bytes()
        original = self.archive.read_bytes()
        malformed = io.BytesIO()
        Container.write_stream(malformed, [(b"ok", 2, "raw"), (b"not zlib", 8, "zlib")], {})
        for changed in (original[:-1], original + b"x", malformed.getvalue()):
            self.archive.write_bytes(changed)
            before = set(self.root.iterdir())
            with self.assertRaises(ValueError):
                index.build_index(self.archive, self.sidecar)
            self.assertEqual(self.archive.read_bytes(), changed)
            self.assertEqual(self.sidecar.read_bytes(), sidecar)
            self.assertEqual(set(self.root.iterdir()), before)

    def test_failed_publication_preserves_files_and_cleans_staging_file(self):
        original, sidecar = self.archive.read_bytes(), self.sidecar.read_bytes()
        before = set(self.root.iterdir())
        with patch.object(index.os, "replace", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                index.build_index(self.archive, self.sidecar)
        self.assertEqual(self.archive.read_bytes(), original)
        self.assertEqual(self.sidecar.read_bytes(), sidecar)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_archive_cannot_be_index_destination_including_aliases(self):
        original = self.archive.read_bytes()
        hardlink, symlink = self.root / "hardlink", self.root / "symlink"
        os.link(self.archive, hardlink)
        symlink.symlink_to(self.archive.name)
        for target in (self.archive, self.archive.resolve(), hardlink, symlink):
            with self.assertRaises(ValueError):
                index.build_index(self.archive, target)
            self.assertEqual(self.archive.read_bytes(), original)

    def test_index_resource_caps(self):
        original = self.sidecar.read_bytes()
        for name, limit in (("MAX_INDEX_BYTES", 100), ("MAX_INDEX_ENTRIES", 1)):
            with patch.object(index, name, limit):
                with self.assertRaises(ValueError):
                    self.read()
                with self.assertRaises(ValueError):
                    index.build_index(self.archive, self.sidecar)
            self.assertEqual(self.sidecar.read_bytes(), original)

    def test_quotas_count_decoded_selected_blocks_not_yielded_slice(self):
        with self.assertRaises(ValueError):
            self.read(9, 10, limits=ResourceLimits(max_output_bytes=512))
        self.assertEqual(self.read(9, 10, limits=ResourceLimits(max_output_bytes=513, max_blocks=1)), b"z")
        with self.assertRaises(ValueError):
            self.read(8, 10, limits=ResourceLimits(max_blocks=1))
        original = self.sidecar.read_bytes()
        with self.assertRaises(ValueError):
            index.build_index(self.archive, self.sidecar, limits=ResourceLimits(max_blocks=1))
        self.assertEqual(self.sidecar.read_bytes(), original)

    def test_time_quota_preserves_sidecar_and_checks_empty_selection(self):
        original = self.sidecar.read_bytes()
        for operation in (
            lambda limits: index.build_index(self.archive, self.sidecar, limits=limits),
            lambda limits: self.read(0, 0, limits=limits),
        ):
            with patch("archon.core.resource_limits.time.monotonic", side_effect=[0, 2]):
                with self.assertRaisesRegex(ValueError, "max_processing_seconds"):
                    operation(ResourceLimits(max_processing_seconds=1))
            self.assertEqual(self.sidecar.read_bytes(), original)

    def test_time_quota_after_fsync_preserves_sidecar_and_cleans_staging(self):
        original = self.sidecar.read_bytes()
        before = set(self.root.iterdir())
        clock = [0]

        def slow_fsync(_):
            clock[0] = 2

        with patch("archon.core.resource_limits.time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(index.os, "fsync", side_effect=slow_fsync):
            with self.assertRaisesRegex(ValueError, "max_processing_seconds"):
                index.build_index(self.archive, self.sidecar,
                                  limits=ResourceLimits(max_processing_seconds=1))
        self.assertEqual(self.sidecar.read_bytes(), original)
        self.assertEqual(set(self.root.iterdir()), before)


if __name__ == "__main__":
    unittest.main()
