"""Regression tests for byte-exact restoration and failure-safe file APIs."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from archon.config.archon_config import ConfigManager, GlobalConfig, LogLevel
from archon.core import native
from archon.core.archon_core import ArchonEngine, CompressionMode, CompressionResult
from archon.format.container import ArchonContainer
from archon.processors.hybrid_modeler import HybridModeler


class BoundedReader(io.BytesIO):
    def read(self, size=-1):
        if not 0 <= size <= 9 * 1024 * 1024:
            raise AssertionError("Unbounded input read")
        return super().read(size)


class ShortWriter(io.BytesIO):
    def write(self, data):
        return super().write(data[:7])


def python_codec(test):
    """Run ``test`` on the Python block codec even when archon-native is installed.

    These tests inject faults and barriers through EntropyCoder.encode/decode;
    the native codec does the same work without calling them.
    """
    return patch.object(native, "DECODE_CODECS", frozenset())(
        patch.object(native, "ENCODE_CODECS", frozenset())(test))


class ReliableCoreTests(unittest.TestCase):
    def test_all_modes_and_data_roundtrip(self):
        samples = [b"", b"\0", b"\xff", bytes(range(256)),
                   b"repetition " * 1000, os.urandom(10001),
                   "Texte UTF-8 : été 🌍".encode() * 100]
        for mode in CompressionMode:
            for data in samples:
                with self.subTest(mode=mode, size=len(data)):
                    engine = ArchonEngine({"block_size": 257})
                    encoded = engine.compress(data, mode)
                    self.assertEqual(ArchonEngine().decompress(encoded), data)
                    result = engine.compression_history[-1]
                    self.assertEqual(result.compressed_size, len(encoded))
                    self.assertEqual(result.original_size, len(data))
                    self.assertEqual(result.compression_mode, mode)
                    self.assertEqual(result.blocks_processed, (len(data) + 256) // 257)

    def test_file_roundtrip_new_instance(self):
        with tempfile.TemporaryDirectory() as folder:
            source, archive, restored = [Path(folder) / n for n in ("input", "data.archon", "restored")]
            data = os.urandom(13001)
            source.write_bytes(data)
            result = ArchonEngine({"block_size": 1024}).compress(source, output_path=archive)
            self.assertIsInstance(result, CompressionResult)
            self.assertEqual(result.get_compressed_size(), archive.stat().st_size)
            self.assertEqual(ArchonEngine().decompress(archive, restored), b"")
            self.assertEqual(restored.read_bytes(), data)

    def test_fresh_process_restores_file(self):
        with tempfile.TemporaryDirectory() as folder:
            archive, restored = [Path(folder) / n for n in ("data.archon", "restored")]
            data = bytes(range(256)) * 51
            ArchonEngine().compress(data, output_path=archive)
            result = subprocess.run(
                [sys.executable, "-c",
                 "import sys; from archon.core.archon_core import ArchonEngine; "
                 "ArchonEngine().decompress(sys.argv[1], sys.argv[2])",
                 str(archive), str(restored)],
                capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(restored.read_bytes(), data)

    def test_cli_separate_processes(self):
        with tempfile.TemporaryDirectory() as folder:
            source, archive, restored = [Path(folder) / n for n in ("input", "data.archon", "restored")]
            data = bytes(range(256)) * 200 + b"tail"
            source.write_bytes(data)
            for arguments in (
                ["compress", str(source), "-o", str(archive)],
                ["decompress", str(archive), "-o", str(restored)],
            ):
                result = subprocess.run(
                    [sys.executable, "-m", "archon.cli", *arguments],
                    capture_output=True, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(restored.read_bytes(), data)

    def test_failed_atomic_replace_cleans_staging_file(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output"
            output.write_bytes(b"keep")
            with patch("archon.utils.file_io.os.replace", side_effect=OSError("disk failure")):
                with self.assertRaises(OSError):
                    ArchonEngine().compress(b"input", output_path=output)
            self.assertEqual(output.read_bytes(), b"keep")
            self.assertEqual(list(Path(folder).iterdir()), [output])

    def test_corrupt_archive_preserves_existing_output(self):
        encoded = ArchonEngine({"block_size": 128}).compress(b"abcdef" * 1000)
        variants = [encoded[:i] for i in (0, 1, len(encoded) // 2, len(encoded) - 1)]
        variants += [encoded + b"junk", encoded[:-1] + bytes([encoded[-1] ^ 1])]
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output"
            for archive in variants:
                output.write_bytes(b"valuable original")
                with self.assertRaises((ValueError, OSError)):
                    ArchonEngine().decompress(archive, output)
                self.assertEqual(output.read_bytes(), b"valuable original")
                self.assertEqual(list(Path(folder).iterdir()), [output])

    @python_codec
    def test_compression_failure_preserves_output(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output"
            output.write_bytes(b"keep")
            engine = ArchonEngine()
            with patch.object(engine.entropy_coder, "encode", side_effect=ValueError("codec failed")):
                with self.assertRaises(ValueError):
                    engine.compress(b"input", output_path=output)
            self.assertEqual(output.read_bytes(), b"keep")
            self.assertEqual(engine.compression_history, [])
            self.assertEqual(list(Path(folder).iterdir()), [output])

    def test_same_file_and_missing_input(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "input"
            source.write_bytes(b"keep")
            for method in (ArchonEngine().compress, ArchonEngine().decompress):
                with self.assertRaises(ValueError):
                    method(source, output_path=source)
                self.assertEqual(source.read_bytes(), b"keep")
            with self.assertRaises(FileNotFoundError):
                ArchonEngine().compress(str(Path(folder) / "missing"))

    def test_streams_bound_reads_and_handle_short_writes(self):
        data = os.urandom(24001)
        archive = ShortWriter()
        stats = ArchonEngine().compress_stream(BoundedReader(data), archive, block_size=1024)
        self.assertEqual(stats["original_size"], len(data))
        self.assertEqual(stats["compressed_size"], len(archive.getvalue()))
        output = ShortWriter()
        ArchonEngine().decompress_stream(BoundedReader(archive.getvalue()), output, block_size=99)
        self.assertEqual(output.getvalue(), data)

    def test_bad_stream_output_fails(self):
        class BrokenWriter:
            def write(self, data):
                return 0
        encoded = ArchonEngine().compress(b"abc")
        with self.assertRaises(OSError):
            ArchonEngine().decompress_stream(io.BytesIO(encoded), BrokenWriter())

    def test_container_input_and_block_order(self):
        data = b"a" * 1024 + os.urandom(1024) + b"short"
        archive = ArchonEngine({"block_size": 1024}).compress(data)
        container = ArchonContainer.deserialize(archive)
        self.assertEqual([b.original_size for b in container.blocks], [1024, 1024, 5])
        self.assertEqual(ArchonEngine().decompress(container), data)

    def test_invalid_config_and_options(self):
        for config in ({"block_size": 0}, {"block_size": True},
                       {"block_size": 8388609}, {"enable_encryption": True},
                       {"enable_neural": True}, {"enable_symbolic": True},
                       {"adaptive_learning": True}, {"max_memory_mb": 1},
                       {"unknown": 1}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                ArchonEngine(config)
        with self.assertRaises(ValueError):
            ArchonEngine().compress(b"abc", "invalid")
        with self.assertRaises(ValueError):
            ArchonEngine().compress_stream(io.BytesIO(), io.BytesIO(), block_size=-1)

    def test_history_is_bounded_and_honest(self):
        engine = ArchonEngine()
        for _ in range(103):
            engine.compress(b"x")
        self.assertEqual(len(engine.compression_history), engine.HISTORY_LIMIT)
        self.assertEqual(engine.get_engine_stats()["learning_cycles"], 0)
        self.assertFalse(engine.get_engine_stats()["adaptive_learning_enabled"])

    def test_hybrid_facade_roundtrip(self):
        model = HybridModeler()
        for data in (b"", bytes(range(256)) * 30, b"x" * 10000):
            self.assertEqual(HybridModeler().restore(model.process(data), len(data)), data)
        self.assertFalse(model.get_detailed_statistics()["experimental_enabled"])


    def test_progress_snapshots_for_files(self):
        data = bytes(range(256)) * 40
        seen = {"compress": [], "decompress": []}
        with tempfile.TemporaryDirectory() as folder:
            source, archive, restored = (Path(folder) / name for name in ("in", "in.archon", "out"))
            source.write_bytes(data)
            engine = ArchonEngine({"block_size": 1000, "max_threads": 2})
            engine.compress(source, output_path=archive, progress=seen["compress"].append)
            engine.decompress(archive, restored, progress=seen["decompress"].append)
            self.assertEqual(restored.read_bytes(), data)
            archive_size = archive.stat().st_size
        expected = {"compress": (len(data), archive_size), "decompress": (archive_size, len(data))}
        for operation, snapshots in seen.items():
            first, final = snapshots[0], snapshots[-1]
            self.assertEqual((first.input_bytes, first.output_bytes, first.blocks), (0, 0, 0))
            self.assertEqual([item.done for item in snapshots].count(True), 1)
            self.assertTrue(final.done)
            self.assertEqual((final.fraction, final.eta), (1.0, 0.0))
            self.assertEqual((final.input_bytes, final.output_bytes), expected[operation])
            self.assertEqual(final.total_input_bytes, expected[operation][0])
            self.assertEqual(final.blocks, 11)
            for field in ("input_bytes", "output_bytes", "blocks", "elapsed"):
                values = [getattr(item, field) for item in snapshots]
                self.assertEqual(values, sorted(values), (operation, field))
            self.assertTrue(any(0 < (item.fraction or 0) < 1 for item in snapshots))

    def test_progress_for_unsized_streams(self):
        class Pipe(io.BytesIO):
            def seekable(self):
                return False

        snapshots = []
        output = io.BytesIO()
        ArchonEngine({"block_size": 100}).compress_stream(
            Pipe(b"x" * 1000), output, progress=snapshots.append)
        self.assertIsNone(snapshots[1].total_input_bytes)
        self.assertEqual((snapshots[1].fraction, snapshots[1].eta), (None, None))
        self.assertEqual(snapshots[-1].fraction, 1.0)
        self.assertEqual(snapshots[-1].output_bytes, len(output.getvalue()))
        with self.assertRaises(TypeError):
            ArchonEngine().compress(b"x", progress="not callable")

    def test_progress_callback_failure_aborts_atomically(self):
        def cancel_early(progress):
            if progress.blocks:
                raise RuntimeError("cancelled")

        def cancel_when_done(progress):
            if progress.done:
                raise RuntimeError("cancelled")

        archive = ArchonEngine({"block_size": 10}).compress(b"abcdef" * 100)
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output"
            for operation, data, cancel in (
                ("compress", b"abcdef" * 100, cancel_early), ("decompress", archive, cancel_early),
                ("compress", b"abcdef" * 100, cancel_when_done),
                ("decompress", archive, cancel_when_done),
            ):
                output.write_bytes(b"keep")
                engine = ArchonEngine({"block_size": 10, "max_threads": 2})
                with self.assertRaisesRegex(RuntimeError, "cancelled"):
                    if operation == "compress":
                        engine.compress(data, output_path=output, progress=cancel)
                    else:
                        engine.decompress(data, output, progress=cancel)
                self.assertEqual(output.read_bytes(), b"keep")
                self.assertEqual(list(Path(folder).iterdir()), [output])
                self.assertEqual(engine.compression_history, [])

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_outputs_honor_umask_and_preserve_existing_mode(self):
        previous = os.umask(0o027)
        self.addCleanup(os.umask, previous)
        with tempfile.TemporaryDirectory() as folder:
            created = Path(folder) / "created"
            ArchonEngine().compress(b"data", output_path=created)
            self.assertEqual(created.stat().st_mode & 0o777, 0o640)
            existing = Path(folder) / "existing"
            existing.write_bytes(b"old")
            existing.chmod(0o604)
            ArchonEngine().decompress(ArchonEngine().compress(b"data"), existing)
            self.assertEqual(existing.read_bytes(), b"data")
            self.assertEqual(existing.stat().st_mode & 0o777, 0o604)


class ConfigurationTests(unittest.TestCase):
    def test_config_json_and_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            manager = ConfigManager()
            manager.global_config.log_level = LogLevel.DEBUG
            manager.global_config.max_threads = 2
            manager.save_config(path)
            with patch.dict(os.environ, {"ARCHON_MAX_THREADS": "3"}):
                loaded = ConfigManager(path)
                self.assertEqual(loaded.global_config.max_threads, 3)
                self.assertEqual(loaded.global_config.log_level, LogLevel.DEBUG)
                self.assertTrue(loaded.validate_config()[0])
            self.assertEqual(json.loads(path.read_text())["global"]["log_level"], "debug")

    def test_config_bare_filename(self):
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as folder:
            try:
                os.chdir(folder)
                ConfigManager().save_config("config.json")
                self.assertTrue(Path("config.json").exists())
            finally:
                os.chdir(old)

    def test_state_is_json_and_invalid_state_leaves_config(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            engine = ArchonEngine(GlobalConfig(default_block_size=123))
            engine.save_state(path)
            restored = ArchonEngine()
            restored.load_state(path)
            self.assertEqual(restored.config["default_block_size"], 123)
            path.write_bytes(b"\x80\x04invalid pickle")
            before = restored.config.copy()
            with self.assertRaises((ValueError, UnicodeError)):
                restored.load_state(path)
            self.assertEqual(restored.config, before)


if __name__ == "__main__":
    unittest.main()
