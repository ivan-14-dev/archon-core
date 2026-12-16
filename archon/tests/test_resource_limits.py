"""Operation quotas and ordered, memory-bounded compression workers."""

import gc
import io
import math
from pathlib import Path
import shutil
import threading
import unittest
import uuid
from dataclasses import FrozenInstanceError
from unittest.mock import patch

from archon.config.archon_config import GlobalConfig
from archon.core.archon_core import ArchonEngine
from archon.core import native
from archon.core.entropy_coder import EntropyCoder
from archon.core.resource_limits import LimitExceeded, ResourceBudget, ResourceLimits
from archon.core.worker_pool import CancelledError, WorkerPool
from archon.format.container import ArchonContainer
from archon.streaming.decoder_stream import ArchonStreamDecoder


class ResourceLimitTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path.cwd() / (".archon-quota-test-" + uuid.uuid4().hex)
        self.folder.mkdir()
        self.addCleanup(shutil.rmtree, self.folder)

    def test_invalid_limits_and_config(self):
        for name in ("max_output_bytes", "max_blocks"):
            for value in (-1, True, False, 1.5, "1", math.nan, math.inf):
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ValueError):
                        ResourceLimits(**{name: value})
                    with self.assertRaises(ValueError):
                        ArchonEngine({name: value})
        for value in (0, -1, True, False, "1", math.nan, math.inf, -math.inf, 10 ** 1000):
            with self.subTest(seconds=value):
                with self.assertRaises(ValueError):
                    ResourceLimits(max_processing_seconds=value)
                with self.assertRaises(ValueError):
                    ArchonEngine({"max_processing_seconds": value})
        with self.assertRaises(FrozenInstanceError):
            ResourceLimits().max_blocks = 1
        with self.assertRaises(TypeError):
            ResourceBudget({})
        for value in (0, True, 1.5):
            with self.assertRaises(ValueError):
                ArchonEngine({"max_threads": value})
        self.assertEqual(GlobalConfig().max_threads, 1)

    def test_reservations_are_cumulative_and_transactional(self):
        budget = ResourceBudget(ResourceLimits(max_output_bytes=4, max_blocks=2))
        budget.check_block(3)
        budget.check_block(1)
        for size in (0, 1):
            with self.assertRaises(LimitExceeded):
                budget.check_block(size)
        self.assertEqual((budget.processed_bytes, budget.block_count), (4, 2))
        for value in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                ResourceBudget().check_block(value)

    def test_empty_and_exact_budgets_are_valid_and_reset(self):
        engine = ArchonEngine({"max_output_bytes": 0, "max_blocks": 0})
        empty = engine.compress(b"")
        self.assertEqual(engine.decompress(empty), b"")
        with self.assertRaises(LimitExceeded):
            engine.compress(b"x")
        archive = ArchonEngine({"block_size": 4}).compress(b"abcdefghijk")
        exact = ArchonEngine({"max_output_bytes": 11, "max_blocks": 3})
        for _ in range(2):
            self.assertEqual(exact.decompress(archive), b"abcdefghijk")
        # A zero-size archive block still consumes a block quota.
        output = io.BytesIO()
        ArchonContainer.write_stream(output, [(b"", 0, "raw")], {})
        with self.assertRaises(LimitExceeded):
            engine.decompress(output.getvalue())

    def test_output_quota_is_decompression_only(self):
        engine = ArchonEngine({"max_output_bytes": 0})
        archive = engine.compress(b"input")
        self.assertGreater(len(archive), 0)
        with self.assertRaises(LimitExceeded):
            engine.decompress(archive)

    def test_oversized_block_is_rejected_before_decode_or_write(self):
        archive = ArchonEngine({"block_size": 4}).compress(b"abcdefghijk")
        for limits in ({"max_output_bytes": 3}, {"max_blocks": 0}):
            engine = ArchonEngine(limits)
            output = io.BytesIO()
            with patch.object(engine.entropy_coder, "decode") as decode:
                with self.assertRaises(LimitExceeded):
                    engine.decompress_stream(io.BytesIO(archive), output)
                decode.assert_not_called()
            self.assertEqual(output.getvalue(), b"")
        engine = ArchonEngine({"max_output_bytes": 7})
        output = io.BytesIO()
        with patch.object(engine.entropy_coder, "decode",
                          wraps=engine.entropy_coder.decode) as decode:
            with self.assertRaises(LimitExceeded):
                engine.decompress_stream(io.BytesIO(archive), output)
            self.assertEqual(decode.call_count, 1)
        self.assertEqual(output.getvalue(), b"abcd")

    def test_file_quota_failure_preserves_destination(self):
        output = self.folder / "output"
        output.write_bytes(b"keep")
        archive = ArchonEngine({"block_size": 4}).compress(b"abcdefghijk")
        for threads in (1, 3):
            engine = ArchonEngine({"block_size": 4, "max_blocks": 1,
                                   "max_threads": threads})
            for method, data in ((engine.compress, b"abcdefghijk"),
                                 (engine.decompress, archive)):
                with self.assertRaises(LimitExceeded):
                    method(data, output_path=output)
                self.assertEqual(output.read_bytes(), b"keep")
                self.assertEqual(list(self.folder.iterdir()), [output])

    def test_monotonic_deadline(self):
        with patch("archon.core.resource_limits.time.monotonic", return_value=10) as clock:
            budget = ResourceBudget(ResourceLimits(max_processing_seconds=2))
            clock.return_value = 11.99
            budget.check_block(1)
            clock.return_value = 12
            with self.assertRaises(LimitExceeded):
                budget.check_block(1)
            self.assertEqual(budget.block_count, 1)

    def test_timeout_after_native_decode_preserves_file(self):
        output = self.folder / "output"
        output.write_bytes(b"keep")
        archive = ArchonEngine().compress(b"x" * 100)
        engine = ArchonEngine({"max_processing_seconds": 1})
        decode = engine.entropy_coder.decode
        with patch("archon.core.resource_limits.time.monotonic", return_value=10) as clock:
            def late_decode(*args):
                data = decode(*args)
                clock.return_value = 11
                return data
            with patch.object(engine.entropy_coder, "decode", side_effect=late_decode):
                with self.assertRaises(LimitExceeded):
                    engine.decompress(archive, output)
        self.assertEqual(output.read_bytes(), b"keep")
        self.assertEqual(list(self.folder.iterdir()), [output])

    def test_timeout_during_short_write(self):
        archive = ArchonEngine().compress(b"abc")
        with patch("archon.core.resource_limits.time.monotonic", return_value=10) as clock:
            class LateWriter(io.BytesIO):
                def write(self, data):
                    clock.return_value = 11
                    return super().write(data[:1])
            output = LateWriter()
            with self.assertRaises(LimitExceeded):
                ArchonEngine({"max_processing_seconds": 1}).decompress_stream(
                    io.BytesIO(archive), output)
            self.assertEqual(len(output.getvalue()), 1)

    def test_timeout_after_footer_exhaustion_including_empty(self):
        for data in (b"", b"abc"):
            archive = ArchonEngine().compress(data)
            with patch("archon.core.resource_limits.time.monotonic", return_value=10) as clock:
                class LateFooter(io.BytesIO):
                    def read(self, size=-1):
                        part = super().read(size)
                        if size == 1 and not part:
                            clock.return_value = 11
                        return part
                with self.assertRaises(LimitExceeded):
                    ArchonEngine({"max_processing_seconds": 1}).decompress_stream(
                        LateFooter(archive), io.BytesIO())

    def test_compression_timeout_after_footer_preserves_file(self):
        output = self.folder / "output"
        output.write_bytes(b"keep")
        write_stream = ArchonContainer.write_stream
        with patch("archon.core.resource_limits.time.monotonic", return_value=10) as clock:
            def late_footer(*args, **kwargs):
                result = write_stream(*args, **kwargs)
                clock.return_value = 11
                return result
            with patch.object(ArchonContainer, "write_stream", side_effect=late_footer):
                with self.assertRaises(LimitExceeded):
                    ArchonEngine({"max_processing_seconds": 1}).compress(
                        b"", output_path=output)
        self.assertEqual(output.read_bytes(), b"keep")
        self.assertEqual(list(self.folder.iterdir()), [output])

    def test_timeout_during_fsync_preserves_destination(self):
        output = self.folder / "output"
        for payload in (b"", b"abc" * 100):
            archive = ArchonEngine().compress(payload)
            for method, data in (("compress", payload), ("decompress", archive)):
                with self.subTest(method=method, size=len(payload)):
                    output.write_bytes(b"keep")
                    engine = ArchonEngine({"max_processing_seconds": 1})
                    with patch("archon.core.resource_limits.time.monotonic", return_value=10) as clock:
                        def late_sync(_):
                            clock.return_value = 11
                        with patch("archon.utils.file_io.os.fsync", side_effect=late_sync) as sync, \
                                patch("archon.utils.file_io.os.replace") as replace:
                            with self.assertRaises(LimitExceeded):
                                getattr(engine, method)(data, output_path=output)
                            sync.assert_called_once()
                            replace.assert_not_called()
                    self.assertEqual(output.read_bytes(), b"keep")
                    self.assertEqual(list(self.folder.iterdir()), [output])
                    self.assertEqual(engine.compression_history, [])

    def test_file_budget_starts_before_input_open_and_is_not_reset(self):
        output = self.folder / "output"
        archive = ArchonEngine().compress(b"abc")
        for method, data in (("compress", b"abc"), ("decompress", archive)):
            with self.subTest(method=method):
                output.write_bytes(b"keep")
                engine = ArchonEngine({"max_processing_seconds": 1})
                with patch("archon.core.resource_limits.time.monotonic", return_value=10) as clock:
                    def late_open(value):
                        clock.return_value = 11
                        return io.BytesIO(value)
                    with patch.object(engine, "_open_input", side_effect=late_open), \
                            patch.object(engine, "_budget", wraps=engine._budget) as budget:
                        with self.assertRaises(LimitExceeded):
                            getattr(engine, method)(data, output_path=output)
                        budget.assert_called_once()
                self.assertEqual(output.read_bytes(), b"keep")
                self.assertEqual(list(self.folder.iterdir()), [output])

    def test_decoder_ranges_count_discarded_blocks_and_validate_footer(self):
        path = self.folder / "archive"
        archive = ArchonEngine({"block_size": 4}).compress(b"abcdefghijk")
        path.write_bytes(archive)
        decoder = ArchonStreamDecoder(limits=ResourceLimits(max_blocks=1))
        with self.assertRaises(LimitExceeded):
            list(decoder.decode_range(path, 0, 0))
        self.assertEqual(decoder.get_decoder_stats()["blocks_processed"], 1)
        decoder = ArchonStreamDecoder(limits=ResourceLimits(max_output_bytes=11, max_blocks=3))
        for _ in range(2):
            self.assertEqual([b.decompressed_data for b in decoder.decode_range(path, 1, 1)],
                             [b"efgh"])
        path.write_bytes(archive[:-1] + bytes([archive[-1] ^ 1]))
        with self.assertRaises(ValueError):
            list(decoder.decode_range(path, 0, 0))


def python_codec(test):
    """Run ``test`` on the Python block codec even when archon-native is installed.

    These tests inject faults and barriers through EntropyCoder.encode/decode;
    the native codec does the same work without calling them.
    """
    return patch.object(native, "DECODE_CODECS", frozenset())(
        patch.object(native, "ENCODE_CODECS", frozenset())(test))


class ParallelCompressionTests(unittest.TestCase):
    def test_worker_pool_runs_in_parallel_reports_errors_and_cancels(self):
        pool = WorkerPool(3, thread_name_prefix="archon-test")
        barrier = threading.Barrier(3, timeout=10)
        futures = [pool.submit(barrier.wait) for _ in range(3)]
        self.assertEqual(sorted(future.result(10) for future in futures), [0, 1, 2])
        failed = pool.submit(int, "x")
        with self.assertRaises(ValueError):
            failed.result(10)

        started = threading.Semaphore(0)
        release = threading.Event()

        def block():
            started.release()
            return release.wait(10)

        running = [pool.submit(block) for _ in range(3)]
        for _ in running:
            self.assertTrue(started.acquire(timeout=10))
        queued = pool.submit(bytes, 4)
        self.assertFalse(queued.done())
        self.assertFalse(running[0].cancel())
        self.assertTrue(queued.cancel())
        late = pool.submit(bytes, 4)
        release.set()
        pool.shutdown(wait=True, cancel_futures=True)
        self.assertTrue(all(future.result(0) for future in running))
        self.assertTrue(late.done())
        with self.assertRaises(CancelledError):
            queued.result()
        self.assertEqual(len(pool._threads), 3)
        self.assertFalse(any(thread.is_alive() for thread in pool._threads))
        with self.assertRaises(RuntimeError):
            pool.submit(bytes, 1)

    def test_abandoned_worker_pool_releases_its_threads(self):
        pool = WorkerPool(2)
        self.assertEqual(pool.submit(sum, (1, 2)).result(10), 3)
        threads = list(pool._threads)
        del pool
        gc.collect()
        for thread in threads:
            thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))

    def test_effective_workers_are_capped_by_memory_and_hard_limit(self):
        engine = ArchonEngine({"max_threads": 1000, "max_memory_mb": 64})
        self.assertEqual(engine._worker_count(8 * 1024 * 1024), 1)
        self.assertLessEqual(engine._worker_count(1024 * 1024), 15)
        self.assertEqual(ArchonEngine({"max_threads": 1000})._worker_count(1), 32)

    @python_codec
    def test_real_workers_have_independent_coders_and_ordered_output(self):
        data = b"a" * 64 + bytes(range(64)) + b"z" * 64
        baseline = ArchonEngine({"block_size": 64}).compress(data)
        barrier = threading.Barrier(3, timeout=10)
        last_finished = threading.Event()
        lock = threading.Lock()
        coders = []
        completion_order = []
        original = EntropyCoder.encode

        def encode(coder, block, params):
            with lock:
                coders.append(coder)
            barrier.wait()
            if block.startswith(b"a") and not last_finished.wait(10):
                raise AssertionError("last worker did not complete")
            result = original(coder, block, params)
            with lock:
                completion_order.append(block[0])
            if block.startswith(b"z"):
                last_finished.set()
            return result

        engine = ArchonEngine({"block_size": 64, "max_threads": 3})
        with patch.object(EntropyCoder, "encode", encode):
            result = engine.compress(data)
        self.assertEqual(len({id(coder) for coder in coders}), 3)
        self.assertNotIn(engine.entropy_coder, coders)
        self.assertLess(completion_order.index(ord("z")), completion_order.index(ord("a")))
        self.assertEqual(result, baseline)
        self.assertEqual(engine.get_engine_stats()["effective_workers"], 3)

    def test_pending_queue_is_bounded_and_cancels_on_writer_failure(self):
        pending = []
        maximum = 0
        cancelled = []
        shutdown = []

        class Future:
            def __init__(self, fn, args):
                self.fn, self.args = fn, args

            def result(self):
                pending.remove(self)
                return self.fn(*self.args)

            def cancel(self):
                cancelled.append(self)
                pending.remove(self)

        class Executor:
            def __init__(self, workers):
                self.workers = workers

            def submit(self, fn, *args):
                nonlocal maximum
                future = Future(fn, args)
                pending.append(future)
                maximum = max(maximum, len(pending))
                return future

            def shutdown(self, **kwargs):
                shutdown.append(kwargs)

        class BrokenWriter(io.BytesIO):
            def write(self, data):
                if self.tell():
                    raise OSError("writer interrupted")
                return super().write(data)

        engine = ArchonEngine({"block_size": 4, "max_threads": 3})
        with patch("archon.core.archon_core.WorkerPool", Executor):
            archive = engine.compress(b"abcd" * 100)
            self.assertEqual(engine.decompress(archive), b"abcd" * 100)
            self.assertEqual(maximum, 3)
            self.assertEqual(pending, [])
            with self.assertRaises(OSError):
                engine.compress_stream(io.BytesIO(b"abcd" * 100), BrokenWriter())
        self.assertEqual(len(cancelled), 2)
        self.assertEqual(pending, [])
        self.assertTrue(all(item == {"wait": True, "cancel_futures": True} for item in shutdown))

    @python_codec
    def test_worker_failure_and_keyboard_interrupt_are_atomic(self):
        folder = Path.cwd() / (".archon-worker-test-" + uuid.uuid4().hex)
        folder.mkdir()
        self.addCleanup(shutil.rmtree, folder)
        output = folder / "output"
        output.write_bytes(b"keep")
        for failure in (RuntimeError("worker failed"), KeyboardInterrupt()):
            engine = ArchonEngine({"max_threads": 3, "block_size": 4})
            with patch.object(EntropyCoder, "encode", side_effect=failure):
                with self.assertRaises(type(failure)):
                    engine.compress(b"abcdefghijklmno", output_path=output)
            self.assertEqual(output.read_bytes(), b"keep")
            self.assertEqual(list(folder.iterdir()), [output])
            self.assertEqual(engine.compression_history, [])


    @python_codec
    def test_parallel_decompression_is_concurrent_and_ordered(self):
        data = bytes(range(256)) * 64
        archive = ArchonEngine({"block_size": 100}).compress(data)
        barrier = threading.Barrier(3, timeout=10)
        lock = threading.Lock()
        coders = []
        original = EntropyCoder.decode

        def decode(coder, encoded, size, params):
            with lock:
                coders.append(coder)
                first = len(coders) <= 3
            if first:
                # Deadlocks (then fails) unless three blocks decode concurrently.
                barrier.wait()
            return original(coder, encoded, size, params)

        engine = ArchonEngine({"max_threads": 3})
        with patch.object(EntropyCoder, "decode", decode):
            self.assertEqual(engine.decompress(archive), data)
        self.assertEqual(len(coders), math.ceil(len(data) / 100))
        self.assertNotIn(engine.entropy_coder, coders)

    @python_codec
    def test_parallel_decompression_failures_preserve_destination(self):
        folder = Path.cwd() / (".archon-worker-test-" + uuid.uuid4().hex)
        folder.mkdir()
        self.addCleanup(shutil.rmtree, folder)
        output = folder / "output"
        archive = ArchonEngine({"block_size": 100}).compress(bytes(range(256)) * 64)
        damaged = bytearray(archive)
        damaged[len(damaged) // 2] ^= 1
        original = EntropyCoder.decode

        def failing_decode(coder, encoded, size, params):
            if failing_decode.calls == 5:
                raise RuntimeError("worker failed")
            failing_decode.calls += 1
            return original(coder, encoded, size, params)

        failing_decode.calls = 0
        for source, decoder, failure in ((bytes(damaged), original, ValueError),
                                         (archive, failing_decode, RuntimeError)):
            output.write_bytes(b"keep")
            with patch.object(EntropyCoder, "decode", decoder):
                with self.assertRaises(failure):
                    ArchonEngine({"max_threads": 4}).decompress(source, output)
            self.assertEqual(output.read_bytes(), b"keep")
            self.assertEqual(list(folder.iterdir()), [output])


if __name__ == "__main__":
    unittest.main()
