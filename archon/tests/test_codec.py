"""Incremental protocol objects, file objects and one-shot helpers."""

import io
import math
import os
import random
import struct
import tempfile
import time
import unittest
from pathlib import Path

from unittest import mock

import archon
from archon import ArchonEngine, Compressor, Decompressor, LimitExceeded, ResourceLimits
from archon.core.entropy_coder import (
    BOOST_BLOCK_SIZE, LZMA_AVAILABLE, ZSTD_AVAILABLE, EntropyCoder, _lzma_raw, _zstd, decode_verified,
    default_block_size, resolve_codec,
)
from archon.format.container import ArchonContainer


DATA = bytes(range(256)) * 300 + os.urandom(5000) + b"archon " * 4000


def chunked(data, seed, largest):
    rng = random.Random(seed)
    position = 0
    while position < len(data):
        size = rng.randint(0, largest)
        yield data[position:position + size]
        position += size


class CodecTests(unittest.TestCase):
    def test_incremental_objects_match_engine_with_any_chunking(self):
        for mode, block_size in (("fast", 1000), ("balanced", 4096), ("ultra", 1 << 20)):
            expected = ArchonEngine({"block_size": block_size}).compress(DATA, mode)
            compressor = Compressor(mode, block_size)
            archive = b"".join(compressor.compress(part) for part in chunked(DATA, 1, 9000))
            archive += compressor.flush()
            self.assertEqual(archive, expected)
            self.assertEqual((compressor.input_bytes, compressor.output_bytes),
                             (len(DATA), len(archive)))
            decompressor = Decompressor()
            restored = b"".join(decompressor.decompress(part) for part in chunked(archive, 2, 7000))
            self.assertEqual(restored + decompressor.flush(), DATA)
            self.assertTrue(decompressor.eof)
            self.assertEqual(decompressor.metadata["mode"], mode)
        small = archon.compress(b"hello archon" * 20, block_size=7)
        decompressor = Decompressor()
        restored = b"".join(decompressor.decompress(small[i:i + 1]) for i in range(len(small)))
        self.assertEqual(restored, b"hello archon" * 20)
        self.assertEqual(archon.decompress(archon.compress(b"")), b"")

    def test_decompressor_rejects_every_single_byte_corruption_like_the_engine(self):
        archive = archon.compress(b"abc" * 40 + os.urandom(30), block_size=64)
        for position in range(len(archive)):
            damaged = bytearray(archive)
            damaged[position] ^= 0x41
            with self.assertRaises(ValueError):
                ArchonEngine().decompress(bytes(damaged))
            decompressor = Decompressor()
            with self.assertRaises(ValueError, msg=position):
                decompressor.decompress(bytes(damaged))
                decompressor.flush()

    def test_decompressor_truncation_trailing_data_limits_and_failed_state(self):
        archive = archon.compress(DATA, block_size=4096)
        decompressor = Decompressor()
        decompressor.decompress(archive[:-1])
        with self.assertRaisesRegex(ValueError, "Truncated"):
            decompressor.flush()
        with self.assertRaisesRegex(ValueError, "failed earlier"):
            decompressor.decompress(archive[-1:])
        with self.assertRaisesRegex(ValueError, "Trailing bytes"):
            Decompressor().decompress(archive + b"\0")
        decompressor = Decompressor()
        decompressor.decompress(archive)
        with self.assertRaisesRegex(ValueError, "Trailing bytes"):
            decompressor.decompress(b"x")
        with self.assertRaises(LimitExceeded):
            Decompressor(limits=ResourceLimits(max_output_bytes=4096)).decompress(archive)
        with self.assertRaises(TypeError):
            Decompressor().decompress("text")
        with self.assertRaisesRegex(ValueError, "already flushed"):
            compressor = Compressor()
            compressor.flush()
            compressor.compress(b"late")

    def test_abandoned_iteration_never_duplicates_or_loses_blocks(self):
        archive = archon.compress(DATA, block_size=4096)
        decompressor = Decompressor()
        blocks = decompressor.iter_decompress(archive[:len(archive) // 2])
        first = next(blocks)
        del blocks
        rest = decompressor.decompress(archive[len(archive) // 2:]) + decompressor.flush()
        self.assertEqual(first + rest, DATA)

    def test_large_payloads_with_mixed_input_types(self):
        data = TEXT + os.urandom(300_000)
        archive = archon.compress(data, block_size=262144)
        kinds = (bytes, bytearray, lambda part: memoryview(bytearray(part)))
        for workers in (1, 3):
            for seed in range(3):
                rng = random.Random(seed)
                decompressor = Decompressor(workers=workers)
                output = [decompressor.decompress(rng.choice(kinds)(part))
                          for part in chunked(archive, seed, 200_000)]
                self.assertEqual(b"".join(output) + decompressor.flush(), data)
        buffer = bytearray(archive)
        decompressor = Decompressor()
        blocks = decompressor.iter_decompress(buffer)
        buffer[:] = bytes(len(buffer))
        self.assertEqual(b"".join(blocks) + decompressor.flush(), data)

    def test_open_binary_text_and_file_objects(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "notes.txt.archon"
            with archon.open(path, "wt", block_size=16) as output:
                output.write("première ligne\nseconde ligne\n")
            with archon.open(path, "rt") as source:
                self.assertEqual(list(source), ["première ligne\n", "seconde ligne\n"])
            buffer = io.BytesIO()
            with archon.open(buffer, "wb", compression="fast", block_size=1000) as output:
                for part in chunked(DATA, 3, 3000):
                    output.write(part)
            self.assertFalse(buffer.closed)
            self.assertEqual(buffer.getvalue(), archon.compress(DATA, "fast", block_size=1000))
            buffer.seek(0)
            with archon.open(buffer) as source:
                self.assertEqual(source.read(10), DATA[:10])
                self.assertEqual(source.readline(), DATA[10:DATA.index(b"\n", 10) + 1])
                self.assertEqual(source.read(), DATA[DATA.index(b"\n", 10) + 1:])
            with self.assertRaises(ValueError):
                archon.open(buffer, "ab")
            with self.assertRaises(ValueError):
                archon.open(buffer, "rb", encoding="utf-8")

    def test_open_write_is_atomic_and_reading_verifies_the_end(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "data.archon"
            path.write_bytes(b"keep")
            with self.assertRaisesRegex(RuntimeError, "stop"):
                with archon.open(path, "wb") as output:
                    output.write(DATA)
                    raise RuntimeError("stop")
            output = archon.open(path, "wb")
            output.write(b"partial")
            output.abort()
            self.assertEqual(path.read_bytes(), b"keep")
            with self.assertRaisesRegex(RuntimeError, "stop"):
                with archon.open(path, "wt") as output:
                    output.write("partial text")
                    raise RuntimeError("stop")
            self.assertEqual(path.read_bytes(), b"keep")
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ["data.archon"])
            with archon.open(path, "wb", block_size=4096) as output:
                output.write(DATA)
            archive = path.read_bytes()
            self.assertEqual(archive, archon.compress(DATA, block_size=4096))
            damaged = bytearray(archive)
            damaged[-1] ^= 1
            with archon.open(io.BytesIO(bytes(damaged))) as source:
                self.assertEqual(source.read(4096), DATA[:4096])
                with self.assertRaisesRegex(ValueError, "footer"):
                    source.read()

    def test_file_helpers_are_atomic_and_parallel(self):
        with tempfile.TemporaryDirectory() as folder:
            source, archive, restored = (Path(folder) / name for name in ("in", "in.archon", "out"))
            source.write_bytes(DATA)
            result = archon.compress_file(source, archive, "ultra", block_size=8192, workers=4)
            self.assertEqual(archive.read_bytes(), archon.compress(DATA, "ultra", block_size=8192))
            self.assertEqual(result.original_size, len(DATA))
            self.assertEqual(archon.decompress_file(archive, restored, workers=4), len(DATA))
            self.assertEqual(restored.read_bytes(), DATA)
            restored.write_bytes(b"keep")
            with self.assertRaises(LimitExceeded):
                archon.decompress_file(archive, restored, limits=ResourceLimits(max_output_bytes=10))
            self.assertEqual(restored.read_bytes(), b"keep")

    def test_parallel_compressor_short_blocks_and_header_metadata(self):
        expected = archon.compress(DATA, "balanced", block_size=4096)
        for workers in (2, 8):
            compressor = Compressor("balanced", 4096, workers=workers)
            archive = b"".join(compressor.compress(part) for part in chunked(DATA, 3, 20000))
            self.assertEqual(archive + compressor.flush(), expected)
        compressor = Compressor("fast", 4096, metadata={"live": {"channel": "c"}, "mode": "x"})
        archive = compressor.compress(b"first") + compressor.flush_block()
        self.assertEqual(compressor.flush_block(), b"")
        archive += compressor.compress(b"second") + compressor.flush()
        decompressor = Decompressor()
        blocks = [(info.block_id, data) for info, data in decompressor.iter_blocks(archive)]
        decompressor.flush()
        self.assertEqual(blocks, [(0, b"first"), (1, b"second")])
        self.assertEqual((decompressor.metadata["live"], decompressor.metadata["mode"]),
                         ({"channel": "c"}, "fast"))
        with self.assertRaises(ValueError):
            Compressor(workers=0)


TEXT = b"".join(b"%06d the quick brown archon jumps over the lazy codec\n" % i for i in range(12000))


def block_codecs(archive):
    return [info.codec for info in ArchonContainer.deserialize(archive).blocks]


@unittest.skipUnless(ZSTD_AVAILABLE, "zstd codec unavailable (Python < 3.14 without backports.zstd)")
class WireCodecTests(unittest.TestCase):
    def test_codecs_round_trip_with_chained_digest_and_auto_prefers_zstd(self):
        archives = {}
        for codec in ("zstd", "zlib"):
            archive = archives[codec] = archon.compress(TEXT, block_size=65536, codec=codec)
            self.assertEqual(set(block_codecs(archive)), {codec})
            self.assertEqual(archive[10:12], b"\x01\x00")
            self.assertEqual(archon.decompress(archive), TEXT)
            self.assertEqual(ArchonEngine().decompress(archive), TEXT)
            engine = ArchonEngine({"block_size": 65536, "codec": codec})
            self.assertEqual(engine.compress(TEXT, "balanced"), archive)
        self.assertEqual(archon.compress(TEXT, block_size=65536), archives["zstd"])
        self.assertLess(len(archives["zstd"]), len(archives["zlib"]))
        with self.assertRaises(ValueError):
            archon.compress(b"x", codec="brotli")
        with self.assertRaises(ValueError):
            ArchonEngine({"codec": "brotli"})

    def test_incompressible_blocks_skip_costly_encoders(self):
        noise = os.urandom(2 * 262144)
        with mock.patch.object(EntropyCoder, "encode", side_effect=AssertionError("encoded")):
            for codec in ("zstd", "zlib"):
                archive = archon.compress(noise, "ultra", block_size=262144, codec=codec)
                self.assertEqual(block_codecs(archive), ["raw", "raw"])
                self.assertEqual(archon.decompress(archive), noise)
        mixed = TEXT[:262144] + noise[:262144]
        self.assertEqual(block_codecs(archon.compress(mixed, block_size=262144)), ["zstd", "raw"])

    def test_zstd_blocks_follow_the_strict_frame_rules(self):
        coder, plain = EntropyCoder(), TEXT[:5000]
        frame = _zstd.compress(plain, 3)
        self.assertEqual(coder.decode(frame, len(plain), {"coder": "zstd"}), plain)
        checksummed = _zstd.compress(plain, options={_zstd.CompressionParameter.checksum_flag: 1})
        no_size = _zstd.compress(plain, options={_zstd.CompressionParameter.content_size_flag: 0})
        invalid = {"trailing": (frame + b"\0", len(plain)), "concatenated": (frame + frame, len(plain)),
                   "truncated": (frame[:-1], len(plain)), "size": (frame, len(plain) - 1),
                   "checksum": (checksummed, len(plain)), "no content size": (no_size, len(plain))}
        for name, (payload, size) in invalid.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "zstd"):
                coder.decode(payload, size, {"coder": "zstd"})

    def test_parallel_decompressor_keeps_order_latency_and_error_order(self):
        archive = archon.compress(DATA, block_size=4096)
        for workers in (2, 8):
            for wait in (True, False):
                decompressor = Decompressor(workers=workers)
                parts = [data for part in chunked(archive, 4, 5000)
                         for data in decompressor.iter_decompress(part, wait=wait)]
                self.assertEqual(b"".join(parts) + decompressor.flush(), DATA)
                self.assertTrue(decompressor.eof)
            decompressor = Decompressor(workers=workers)
            self.assertEqual(decompressor.decompress(archive[:-1]), DATA)
            self.assertEqual(decompressor.decompress(archive[-1:]) + decompressor.flush(), b"")
        blocks = ArchonContainer.deserialize(archive).blocks
        damaged = bytearray(archive)
        damaged[blocks[4].offset - 1] ^= 1
        for workers in (1, 4):
            decompressor, seen = Decompressor(workers=workers), []
            with self.assertRaisesRegex(ValueError, "checksum"):
                for info, _data in decompressor.iter_blocks(bytes(damaged)):
                    seen.append(info.block_id)
            self.assertEqual(seen, [0, 1, 2])
        self.assertEqual(archon.decompress(archive, workers=4), DATA)

    def test_iterator_abandoned_at_the_footer(self):
        # Slow decoding keeps every block queued until the footer is parsed.
        archive = archon.compress(DATA[:12000], block_size=4096)
        plain = DATA[:12000]

        def slow(*args):
            time.sleep(0.05)
            return decode_verified(*args)

        for workers in (1, 4):
            with self.subTest(workers=workers), mock.patch("archon.codec.decode_verified", slow):
                decompressor = Decompressor(workers=workers)
                iterator = decompressor.iter_decompress(archive)
                first = next(iterator)
                del iterator
                self.assertFalse(decompressor.eof)
                rest = b"".join(decompressor.iter_decompress())
                self.assertEqual(first + rest + decompressor.flush(), plain)
                self.assertTrue(decompressor.eof)
                self.assertEqual(decompressor.summary["block_count"], len(ArchonContainer.deserialize(archive).blocks))
                decompressor = Decompressor(workers=workers)
                next(decompressor.iter_decompress(archive))
                with self.assertRaisesRegex(ValueError, "Trailing"):
                    list(decompressor.iter_decompress(b"G" * 32))


def x86_calls(size, seed=7):
    """Machine-code-like bytes: calls to a few functions, as relative offsets (what the x86 filter undoes)."""
    rng = random.Random(seed)
    targets = [rng.randrange(1 << 22) for _ in range(64)]
    fillers = [rng.randbytes(rng.randint(1, 6)) for _ in range(32)]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(fillers)
        out += b"\xe8" + struct.pack("<i", rng.choice(targets) - (len(out) + 5))
    return bytes(out[:size])


def stereo_wave(size):
    samples = (struct.pack("<hh", int(9000 * math.sin(i / 37)), int(7000 * math.cos(i / 53)))
               for i in range(size // 4 + 1))
    return b"".join(samples)[:size]


@unittest.skipUnless(LZMA_AVAILABLE, "lzma codec unavailable (Python built without liblzma)")
class BoostModeTests(unittest.TestCase):
    def test_boost_picks_a_filter_per_block_and_round_trips(self):
        parts = {"delta": stereo_wave(120_000), "x86": x86_calls(120_000), "none": TEXT[:120_000]}
        data = b"".join(parts.values())
        archive = archon.compress(data, "boost", block_size=120_000)
        self.assertEqual(block_codecs(archive), ["lzma"] * 3)
        container = ArchonContainer.deserialize(archive)
        filters = [archive[info.offset + 64 + struct.unpack_from("<I", archive, info.offset + 28)[0]]
                   for info in container.blocks]
        self.assertEqual(filters, [2, 1, 0])
        self.assertEqual(archon.decompress(archive), data)
        self.assertEqual(archon.decompress(archive, workers=3), data)
        for name, part in parts.items():
            with self.subTest(name):
                self.assertLess(len(archon.compress(part, "boost")), len(archon.compress(part, "ultra")))

    def test_boost_defaults_to_lzma_and_8_mib_blocks_unless_told_otherwise(self):
        self.assertEqual(resolve_codec("auto", "boost"), "lzma")
        self.assertEqual(resolve_codec("auto", "ultra"), "zstd" if ZSTD_AVAILABLE else "zlib")
        self.assertEqual(resolve_codec("zstd", "boost"), "zstd")
        self.assertEqual(default_block_size("boost", 1 << 20), BOOST_BLOCK_SIZE)
        self.assertEqual(default_block_size("ultra", 1 << 20), 1 << 20)
        plain = TEXT[:5000]
        sizes = {
            "library": archon.compress(plain, "boost"),
            "engine": ArchonEngine().compress(plain, "boost"),
            "explicit": archon.compress(plain, "boost", block_size=65536),
            "configured": ArchonEngine({"default_block_size": 131072}).compress(plain, "boost"),
            "ultra": archon.compress(plain, "ultra"),
        }
        for name, expected in {"library": BOOST_BLOCK_SIZE, "engine": BOOST_BLOCK_SIZE, "explicit": 65536,
                               "configured": 131072, "ultra": 1 << 20}.items():
            with self.subTest(name):
                decompressor = Decompressor()
                self.assertEqual(decompressor.decompress(sizes[name]) + decompressor.flush(), plain)
                self.assertEqual(decompressor.metadata["block_size"], expected)
                self.assertEqual(block_codecs(sizes[name]), ["zstd" if name == "ultra" else "lzma"])
        self.assertEqual(Compressor("boost").block_size, BOOST_BLOCK_SIZE)

    def test_lzma_blocks_follow_the_strict_payload_rules(self):
        coder, plain = EntropyCoder(), TEXT[:5000]
        payload = b"\x00" + _lzma_raw(plain, b"\x00", 6, None)
        self.assertEqual(coder.decode(payload, len(plain), {"coder": "lzma"}), plain)
        delta = b"\x02\x03" + _lzma_raw(plain, b"\x02\x03", 6, None)
        self.assertEqual(coder.decode(delta, len(plain), {"coder": "lzma"}), plain)
        invalid = {"empty": (b"", 0), "unknown filter": (b"\x03" + payload[1:], len(plain)),
                   "no delta distance": (b"\x02", 0), "trailing": (payload + b"\0", len(plain)),
                   "truncated": (payload[:-1], len(plain)), "size": (payload, len(plain) - 1),
                   "larger size": (payload, len(plain) + 1), "concatenated": (payload + payload[1:], len(plain)),
                   "no dictionary reset": (b"\x00\x02\x00\x00x\x00", 1)}
        for name, (data, size) in invalid.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "lzma"):
                coder.decode(data, size, {"coder": "lzma"})
        with self.assertRaisesRegex(ValueError, "lzma level"):
            coder.encode(plain, {"coder": "lzma", "level": 10})


if __name__ == "__main__":
    unittest.main()
