"""The native codec (archon-native, Rust) must behave exactly like the Python one."""

import hashlib
import io
import os
import random
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from archon.core import entropy_coder, native
from archon.core.archon_core import ArchonEngine
from archon.core.entropy_coder import EntropyCoder

try:
    import archon_native
except ImportError:  # the pure Python edition
    archon_native = None

ZSTD = entropy_coder.ZSTD_AVAILABLE
LIBRARY_ERROR = "Invalid zstd block: Unable to decompress Zstandard data: "


def _python():
    """Patches that make entropy_coder use the Python implementation only."""
    return (patch.object(native, "ENCODE_CODECS", frozenset()), patch.object(native, "DECODE_CODECS", frozenset()))


def _python_encode(block, level, codec):
    with _python()[0], _python()[1]:
        return entropy_coder.encode_record(EntropyCoder(), block, level, codec)


def _python_decode(payload, size, codec, checksum):
    with _python()[0], _python()[1]:
        return entropy_coder.decode_verified(EntropyCoder(), payload, size, codec, checksum)


def _python_plain_decode(payload, size, codec):
    with _python()[0], _python()[1]:
        return EntropyCoder().decode(payload, size, {"coder": codec})


def _outcome(function, *args):
    try:
        return "ok", function(*args)
    except ValueError as error:
        return "error", str(error)


def _same_zstd_library():
    try:
        import backports.zstd as zstd  # Python < 3.14
    except ImportError:
        import compression.zstd as zstd
    return ".".join(map(str, zstd.zstd_version_info)) == archon_native.ZSTD_VERSION


def _samples():
    rng = random.Random(7)
    text = b"ARCHON verified blocks: " * 50000
    noise = bytes(rng.getrandbits(8) for _ in range(300_000))
    return [b"", b"a", text[:257], text[:513], text[:65536], text[:1 << 20], noise, text[:200_000] + noise]


@unittest.skipUnless(archon_native is not None and native.AVAILABLE, "archon-native is not installed")
@unittest.skipUnless(ZSTD, "zstd is not available")
class NativeCodecTests(unittest.TestCase):
    def test_zstd_records_are_byte_identical(self):
        if not _same_zstd_library():
            self.skipTest("Python and native use different libzstd versions")
        for level in (1, 3, 6, 17):
            for block in _samples():
                with self.subTest(level=level, size=len(block)):
                    nat = entropy_coder.encode_record(EntropyCoder(), block, level, "zstd")
                    self.assertEqual(nat, _python_encode(block, level, "zstd"))

    def test_cross_decoding(self):
        for codec in ("zstd", "zlib"):
            for block in _samples():
                with self.subTest(codec=codec, size=len(block)):
                    payload, size, wire, checksum = _python_encode(block, 6, codec)
                    self.assertEqual(entropy_coder.decode_verified(EntropyCoder(), payload, size, wire, checksum), block)
                    payload, size, wire, checksum = entropy_coder.encode_record(EntropyCoder(), block, 6, codec)
                    self.assertEqual(_python_decode(payload, size, wire, checksum), block)

    def test_same_errors_on_invalid_blocks(self):
        block = b"ARCHON verified blocks: " * 4000
        cases = []
        for codec in ("zstd", "zlib"):
            payload, size, wire, checksum = _python_encode(block, 6, codec)
            fix = lambda data: hashlib.sha256(data).digest()
            cases += [
                (payload, size, wire, b"\0" * 32),                       # checksum mismatch
                (payload, size + 1, wire, checksum),                     # announced size too large
                (payload, size - 1, wire, checksum),                     # announced size too small
                (payload + b"\0", size, wire, fix(payload + b"\0")),     # trailing data
                (payload[:-1], size, wire, fix(payload[:-1])),           # truncated
                (payload, 9 << 20, wire, checksum),                      # over 8 MiB
            ]
        cases += [(b"abc", 4, "raw", hashlib.sha256(b"abc").digest()),
                  (b"\0" * (8 * 1024 * 1024 + 65537), 0, "raw",
                   hashlib.sha256(b"\0" * (8 * 1024 * 1024 + 65537)).digest())]
        for payload, size, codec, checksum in cases:
            with self.subTest(codec=codec, size=size, length=len(payload)):
                expected = _outcome(_python_decode, payload, size, codec, checksum)
                actual = _outcome(entropy_coder.decode_verified, EntropyCoder(), payload, size, codec, checksum)
                self.assertEqual(expected[0], "error")
                self.assertEqual(actual, expected)

    def test_differential_fuzzing(self):
        """Random corruptions (with a matching checksum) get the same verdict from both."""
        rng = random.Random(2026)
        block = (b"ARCHON " * 3000) + bytes(rng.getrandbits(8) for _ in range(3000))
        iterations = int(os.environ.get("ARCHON_FUZZ_ITERATIONS", "1500"))
        for codec in ("zstd", "zlib"):
            payload, size, wire, _ = _python_encode(block, 6, codec)
            for _ in range(iterations):
                data = bytearray(payload)
                for _ in range(rng.randint(1, 4)):
                    action = rng.random()
                    if action < 0.6 and data:
                        data[rng.randrange(len(data))] ^= 1 << rng.randrange(8)
                    elif action < 0.8 and data:
                        del data[rng.randrange(len(data)):][:rng.randint(1, 16)]
                    else:
                        data.insert(rng.randrange(len(data) + 1), rng.getrandbits(8))
                data = bytes(data)
                announced = size if rng.random() < 0.8 else rng.randint(0, 2 * size)
                checksum = hashlib.sha256(data).digest()
                checks = (
                    (_outcome(_python_decode, data, announced, wire, checksum),
                     _outcome(entropy_coder.decode_verified, EntropyCoder(), data, announced, wire, checksum)),
                    # The container reader checks the SHA-256 itself, then calls decode().
                    (_outcome(_python_plain_decode, data, announced, wire),
                     _outcome(EntropyCoder().decode, data, announced, {"coder": wire})),
                )
                for expected, actual in checks:
                    if expected[0] == actual[0] == "error" and (wire == "zlib" or (
                            expected[1].startswith(LIBRARY_ERROR) and actual[1].startswith(LIBRARY_ERROR))):
                        # Both reject. Texts from the inflate libraries, or from libzstd
                        # (one-shot vs streaming decoder), may name another cause.
                        continue
                    self.assertEqual(actual, expected, f"{codec}: {data.hex()[:80]}… size {announced}")

    def test_engine_archives_identical_with_and_without_native(self):
        if not _same_zstd_library():
            self.skipTest("Python and native use different libzstd versions")
        data = b"".join(_samples())
        for config in ({"codec": "zstd", "block_size": 65536}, {"codec": "zstd"}):
            with self.subTest(config=config):
                native_archive = ArchonEngine(config).compress(data)
                with _python()[0], _python()[1]:
                    python_archive = ArchonEngine(config).compress(data)
                self.assertEqual(native_archive, python_archive)
                self.assertEqual(ArchonEngine().decompress(python_archive), data)

    def test_parallel_threads(self):
        blocks = _samples()
        records = [entropy_coder.encode_record(EntropyCoder(), b, 3, "zstd") for b in blocks]
        failures = []

        def work():
            try:
                for block, (payload, size, wire, checksum) in zip(blocks, records):
                    assert entropy_coder.decode_verified(EntropyCoder(), payload, size, wire, checksum) == block
            except Exception as error:  # pragma: no cover - reported below
                failures.append(error)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])

    def test_lzma_and_bad_arguments_use_python(self):
        block = b"lzma stays in Python " * 100
        payload, size, wire, checksum = entropy_coder.encode_record(EntropyCoder(), block, 6, "lzma")
        self.assertEqual(entropy_coder.decode_verified(EntropyCoder(), payload, size, wire, checksum), block)
        for level in (True, 2.5, 99):
            with self.subTest(level=level), self.assertRaises(ValueError):
                entropy_coder.encode_record(EntropyCoder(), b"hi", level, "zstd")
        with self.assertRaises(ValueError):
            entropy_coder.decode_verified(EntropyCoder(), b"x", -1, "raw", hashlib.sha256(b"x").digest())

    def test_streaming_codec_roundtrip(self):
        import archon
        data = b"".join(_samples())
        for block_size in (65536, 1 << 20):
            with self.subTest(block_size=block_size):
                archive = archon.compress(data, mode="fast")
                self.assertEqual(archon.decompress(archive), data)
                output = io.BytesIO()
                ArchonEngine({"block_size": block_size}).compress_stream(io.BytesIO(data), output)
                self.assertEqual(archon.decompress(output.getvalue()), data)


class NativeSwitchTests(unittest.TestCase):
    def test_archon_native_0_disables_it(self):
        code = "from archon.core import native; print(native.AVAILABLE, native.describe()['available'])"
        env = {**os.environ, "ARCHON_NATIVE": "0"}
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
        self.assertEqual(result.stdout.split(), ["False", "False"])


if __name__ == "__main__":
    unittest.main()
