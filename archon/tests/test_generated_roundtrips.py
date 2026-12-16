"""Seeded generative coverage without optional property-testing dependencies."""

import hashlib
import io
import random
import unittest

from archon.core.archon_core import ArchonEngine, CompressionMode
from archon.format.container import ArchonContainer


class GeneratedRoundtripTests(unittest.TestCase):
    def test_seeded_corpora_sizes_modes_and_blocks(self):
        randomizer = random.Random(0xA2C40)
        for case in range(100):
            size = randomizer.choice((0, 1, 2, 31, 32, 33, 255, 256, 257, 4097))
            kind = case % 5
            if kind == 0:
                data = randomizer.randbytes(size)
            elif kind == 1:
                data = bytes([randomizer.randrange(256)]) * size
            elif kind == 2:
                pattern = randomizer.randbytes(randomizer.randint(1, 17))
                data = (pattern * (size // len(pattern) + 1))[:size]
            elif kind == 3:
                data = bytes(index % 256 for index in range(size))
            else:
                pattern = "été 🌍\x00".encode()
                data = (pattern * (size // len(pattern) + 1))[:size]
            block_size = randomizer.choice((1, 7, 31, 32, 257, 4096))
            mode = list(CompressionMode)[case % len(CompressionMode)]
            with self.subTest(case=case, size=size, block_size=block_size, mode=mode):
                sequential = ArchonEngine({"block_size": block_size}).compress(data, mode)
                parallel = ArchonEngine({"block_size": block_size, "max_threads": 3}).compress(data, mode)
                self.assertEqual(parallel, sequential)
                restored = ArchonEngine({"max_output_bytes": size}).decompress(parallel)
                self.assertEqual(restored, data)

    def test_seeded_mutations_and_all_truncations_are_rejected(self):
        randomizer = random.Random(202607)
        for data in (b"", b"x", b"a" * 65, randomizer.randbytes(65)):
            archive = ArchonEngine({"block_size": 32}).compress(data)
            for end in range(len(archive)):
                with self.subTest(size=len(data), truncated=end):
                    with self.assertRaises(ValueError):
                        ArchonEngine().decompress(archive[:end])
            for _ in range(40):
                damaged = bytearray(archive)
                position = randomizer.randrange(len(damaged))
                damaged[position] ^= 1 << randomizer.randrange(8)
                with self.subTest(size=len(data), mutated=position):
                    with self.assertRaises(ValueError):
                        ArchonEngine().decompress(bytes(damaged))
            with self.assertRaises(ValueError):
                ArchonEngine().decompress(archive + b"\x00")

    def test_exact_eight_mib_and_multiblock_boundaries_with_bounded_streams(self):
        block_size = ArchonContainer.MAX_BLOCK_SIZE

        class GeneratedReader:
            def __init__(self, size):
                self.remaining = size
                self.digest = hashlib.sha256()
                self.reads = []

            def read(self, size):
                if not 0 <= size <= block_size:
                    raise AssertionError("unbounded input request")
                count = min(size, self.remaining)
                self.remaining -= count
                data = b"x" * count
                self.digest.update(data)
                self.reads.append(count)
                return data

        class BoundedArchive(io.BytesIO):
            def read(self, size=-1):
                if not 0 <= size <= ArchonContainer.MAX_COMPRESSED_SIZE:
                    raise AssertionError("unbounded archive request")
                return super().read(size)

        class HashWriter:
            def __init__(self):
                self.digest = hashlib.sha256()
                self.size = 0
                self.maximum_write = 0

            def write(self, data):
                if len(data) > 65536:
                    raise AssertionError("unbounded output request")
                self.maximum_write = max(self.maximum_write, len(data))
                # Exercise short writes without retaining restored bytes.
                part = data[:32767]
                self.digest.update(part)
                self.size += len(part)
                return len(part)

        for size in (block_size - 1, block_size, block_size + 1, 2 * block_size + 1):
            with self.subTest(size=size):
                reader = GeneratedReader(size)
                archive = BoundedArchive()
                engine = ArchonEngine({"max_threads": 2})
                stats = engine.compress_stream(reader, archive, block_size=block_size)
                self.assertEqual(stats["block_count"], (size + block_size - 1) // block_size)
                self.assertLess(len(archive.getvalue()), 32768)
                archive.seek(0)
                writer = HashWriter()
                ArchonEngine({"max_output_bytes": size}).decompress_stream(
                    archive, writer, block_size=65536)
                self.assertEqual(writer.size, size)
                self.assertEqual(writer.digest.digest(), reader.digest.digest())
                self.assertEqual(reader.remaining, 0)


if __name__ == "__main__":
    unittest.main()
