"""Lossless ARCHON engine. Experimental transforms are not archive codecs."""

import io
import json
import os
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict

from archon.config.archon_config import ConfigManager, GlobalConfig
from archon.core.entropy_coder import (
    EntropyCoder, decode_verified, default_block_size, encode_block, encoder_workspace,
    level_for, resolve_codec,
)
from archon.core.progress import CountingReader, ProgressTracker
from archon.core.resource_limits import ResourceBudget, ResourceLimits
from archon.format.container import ArchonContainer
from archon.core.worker_pool import WorkerPool
from archon.utils.file_io import atomic_binary_writer


class CompressionMode(Enum):
    BOOST = "boost"  # strongest: lzma 9e with per-block filters, 8 MiB blocks
    ULTRA = "ultra"
    BALANCED = "balanced"
    FAST = "fast"
    STREAMING = "streaming"


@dataclass
class CompressionResult:
    original_size: int
    compressed_size: int
    compression_ratio: float
    processing_time: float
    entropy_reduction: float = 0.0
    pipeline_used: str = "zlib"
    blocks_processed: int = 0
    model_updates: int = 0
    security_level: str = "checksum"
    data_type: str = "binary"
    subtype: str = "data"
    features: Dict[str, Any] = field(default_factory=dict)
    compression_mode: CompressionMode = CompressionMode.BALANCED
    model_id: str = "none"

    def get_compressed_size(self) -> int:
        return self.compressed_size


class ArchonEngine:
    """Independent zlib/raw blocks with strict validation and atomic file output.

    Bytes-returning APIs necessarily retain the output in memory. Use a file
    destination or stream APIs for bounded memory. Caller-owned output streams
    can contain a validated prefix on failure; file destinations are atomic.
    max_output_bytes limits decompression only; block/time quotas apply to both
    directions. Deadlines are cooperative, not native-call preemption.
    max_threads requests compression and decompression workers; the effective
    count is capped at 32 and further reduced by max_memory_mb, the block
    size (the 8 MiB maximum when decoding) and the encoder's workspace.
    Without an explicit block size, boost mode uses 8 MiB blocks. This is a bounded working-set
    estimate, not a process-wide RSS limit. Output order never changes.
    ``progress`` callbacks receive a Progress snapshot at each block boundary
    and once with done=True after all data is written and verified, just before
    a file destination is published; raising from a callback cancels the
    operation and preserves the destination.
    """

    HISTORY_LIMIT = 100
    MAX_WORKERS = 32

    def __init__(self, config=None):
        if config is None:
            config = ConfigManager().global_config
        elif isinstance(config, ConfigManager):
            config = config.global_config
        if isinstance(config, GlobalConfig):
            config = asdict(config)
        self.config = asdict(GlobalConfig.from_mapping(config))
        self.entropy_coder = EntropyCoder()
        self.lock = threading.RLock()
        self.compression_history = []
        self.learning_cycles = 0
        self.adaptive_weights = {}
        self.model_cache = {}
        self.total_compression_gain = 0.0
        self.effective_workers = 1

    def _budget(self, *, compressing=False):
        config = GlobalConfig.from_mapping(self.config)
        return ResourceBudget(ResourceLimits(
            None if compressing else config.max_output_bytes,
            config.max_blocks, config.max_processing_seconds,
        ))

    def _worker_count(self, block_size, workspace=0):
        config = GlobalConfig.from_mapping(self.config)
        # Reserve input, encoded result and framing/copy space per in-flight
        # block, plus native codec workspace. Also leave one slot for the writer.
        slot_bytes = 3 * block_size + 1024 * 1024 + workspace
        memory_slots = max(1, config.max_memory_mb * 1024 * 1024 // slot_bytes - 1)
        return min(config.max_threads, self.MAX_WORKERS, memory_slots)

    def _block_size(self, block_size=None, mode=None):
        config = GlobalConfig.from_mapping(self.config)
        size = block_size if block_size is not None else config.default_block_size
        if size is None:
            size = min(max(default_block_size(mode, 1024 * 1024), config.min_block_size),
                       config.max_block_size)
        if type(size) is not int or not 1 <= size <= config.max_block_size:
            raise ValueError("Block size must be between 1 and max_block_size")
        return size

    @staticmethod
    def _open_input(data):
        if isinstance(data, bytes):
            return io.BytesIO(data)
        if isinstance(data, (str, os.PathLike)):
            return open(data, "rb")
        if isinstance(data, ArchonContainer):
            return io.BytesIO(data.serialize())
        raise TypeError("Input must be bytes, a file path or an ArchonContainer")

    @staticmethod
    def _check_destination(data, output_path):
        if isinstance(data, (str, os.PathLike)):
            source = os.path.realpath(data)
            destination = os.path.realpath(output_path)
            if source == destination:
                raise ValueError("Input and output must be different files")
            if os.path.exists(output_path) and os.path.samefile(data, output_path):
                raise ValueError("Input and output must be different files")

    def _compress_to_stream(self, source, destination, mode, block_size, budget,
                            tracker=None):
        tracker = ProgressTracker("compress") if tracker is None else tracker
        codec = resolve_codec(self.config["codec"], mode)
        level = level_for(mode.value, codec)
        self.effective_workers = self._worker_count(
            block_size, encoder_workspace(codec, level, block_size))

        def inputs():
            while True:
                budget.check_time()
                block = source.read(block_size)
                if not isinstance(block, bytes):
                    raise TypeError("Input stream must return bytes")
                if len(block) > block_size:
                    raise ValueError("Input stream returned more bytes than requested")
                budget.check_time()
                if not block:
                    return
                budget.check_block(len(block))
                tracker.add(input_bytes=len(block))
                yield block

        def encode(block, coder):
            return encode_block(coder, block, level, codec)

        def encode_independent(block):
            return encode(block, EntropyCoder())

        def blocks():
            if self.effective_workers == 1:
                for block in inputs():
                    result = encode(block, self.entropy_coder)
                    budget.check_time()
                    yield result
                    # Resumed by the writer: the previous block is written.
                    tracker.add(blocks=1)
                    tracker.report()
                return
            executor = WorkerPool(self.effective_workers)
            pending = deque()
            source_blocks = inputs()
            exhausted = False
            try:
                while True:
                    while not exhausted and len(pending) < self.effective_workers:
                        block = next(source_blocks, None)
                        if block is None:
                            exhausted = True
                        else:
                            pending.append(executor.submit(encode_independent, block))
                    if not pending:
                        break
                    budget.check_time()
                    result = pending.popleft().result()
                    budget.check_time()
                    yield result
                    del result
                    tracker.add(blocks=1)
                    tracker.report()
            finally:
                for future in pending:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)

        class CheckedWriter:
            def write(self, data):
                budget.check_time()
                written = destination.write(data)
                budget.check_time()
                if type(written) is int:
                    tracker.add(output_bytes=written)
                return written

        records = blocks()
        try:
            stats = ArchonContainer.write_stream(
                CheckedWriter(), records,
                {"codec": codec, "mode": mode.value, "block_size": block_size},
                chain=True,
            )
            budget.check_time()
            return stats
        finally:
            records.close()

    def _record_result(self, stats, mode, elapsed):
        original = stats["original_size"]
        result = CompressionResult(
            original_size=original,
            compressed_size=stats["compressed_size"],
            compression_ratio=stats["compressed_size"] / original if original else 0.0,
            processing_time=elapsed,
            blocks_processed=stats["block_count"],
            compression_mode=mode,
        )
        self.compression_history.append(result)
        del self.compression_history[:-self.HISTORY_LIMIT]
        return result

    def compress(self, input_data, mode=CompressionMode.BALANCED, output_path=None,
                 *, progress=None, block_size=None):
        mode = CompressionMode(mode)
        with self.lock:
            block_size = self._block_size(block_size, mode)
            started = time.perf_counter()
            budget = self._budget(compressing=True)
            if output_path is not None:
                self._check_destination(input_data, output_path)
            with self._open_input(input_data) as source:
                tracker = ProgressTracker("compress", progress, source)
                tracker.report()
                if output_path is None:
                    destination = io.BytesIO()
                    stats = self._compress_to_stream(
                        source, destination, mode, block_size, budget, tracker)
                    data = destination.getvalue()
                    tracker.report(done=True)
                else:
                    with atomic_binary_writer(
                            output_path, before_replace=self._finish(budget, tracker)) as destination:
                        stats = self._compress_to_stream(
                            source, destination, mode, block_size, budget, tracker)
            result = self._record_result(stats, mode, time.perf_counter() - started)
            return data if output_path is None else result

    @staticmethod
    def _finish(budget, tracker):
        """Final checks run just before publication, so a failing final
        progress callback still leaves an existing destination untouched."""
        def before_replace():
            budget.check_time()
            tracker.report(done=True)
        return before_replace

    def compress_stream(self, input_stream, output_stream,
                        mode=CompressionMode.BALANCED, block_size=None, *, progress=None):
        if input_stream is output_stream:
            raise ValueError("Input and output streams must differ")
        mode = CompressionMode(mode)
        with self.lock:
            size = self._block_size(block_size, mode)
            started = time.perf_counter()
            budget = self._budget(compressing=True)
            tracker = ProgressTracker("compress", progress, input_stream)
            tracker.report()
            stats = self._compress_to_stream(
                input_stream, output_stream, mode, size, budget, tracker)
            tracker.report(done=True)
            self._record_result(stats, mode, time.perf_counter() - started)
            return stats

    def decompress_stream(self, input_stream, output_stream, block_size=None, *, progress=None):
        if input_stream is output_stream:
            raise ValueError("Input and output streams must differ")
        size = self._block_size(block_size)
        budget = self._budget()
        tracker = ProgressTracker("decompress", progress, input_stream)
        tracker.report()
        stats = self._decompress_to_stream(input_stream, output_stream, size, budget, tracker)
        tracker.report(done=True)
        return stats

    def _decoded_blocks(self, source, budget):
        """Yield decoded blocks in archive order, decoding ahead in parallel.

        Quotas are reserved in this thread before a block is submitted; workers
        verify each payload checksum, then decode it. Like the sequential path,
        integrity is complete only once the iterator is exhausted.
        """
        workers = self._worker_count(ArchonContainer.MAX_BLOCK_SIZE)
        if workers == 1:
            records = ArchonContainer.iter_blocks(source)
            try:
                for encoded, original_size, codec in records:
                    budget.check_block(original_size)
                    decoded = self.entropy_coder.decode(encoded, original_size, {"coder": codec})
                    budget.check_time()
                    yield decoded
            finally:
                records.close()
            return
        _, header = ArchonContainer._read_header(source)
        records = ArchonContainer._iter_records(source, header, verify=False)
        try:
            executor = WorkerPool(workers)
            pending = deque()
            exhausted = False
            try:
                while True:
                    while not exhausted and len(pending) < workers:
                        record = next(records, None)
                        if record is None:
                            exhausted = True
                        else:
                            info, encoded = record
                            budget.check_block(info.original_size)
                            pending.append(executor.submit(
                                decode_verified, EntropyCoder(), encoded,
                                info.original_size, info.codec, info.checksum))
                            del encoded, record
                    if not pending:
                        break
                    budget.check_time()
                    decoded = pending.popleft().result()
                    budget.check_time()
                    yield decoded
                    del decoded
            finally:
                for future in pending:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
        finally:
            records.close()

    def _decompress_to_stream(self, input_stream, output_stream, size, budget, tracker=None):
        tracker = ProgressTracker("decompress") if tracker is None else tracker
        if tracker.enabled:
            input_stream = CountingReader(input_stream, tracker)
        budget.check_time()
        total = 0
        count = 0
        blocks = self._decoded_blocks(input_stream, budget)
        try:
            for decoded in blocks:
                for offset in range(0, len(decoded), size):
                    remaining = memoryview(decoded)[offset:offset + size]
                    while remaining:
                        budget.check_time()
                        written = output_stream.write(remaining)
                        budget.check_time()
                        if type(written) is not int or not 0 < written <= len(remaining):
                            raise OSError("Output stream failed to write data")
                        remaining = remaining[written:]
                total += len(decoded)
                count += 1
                budget.check_time()
                tracker.add(output_bytes=len(decoded), blocks=1)
                tracker.report()
        finally:
            blocks.close()
        budget.check_time()
        return {"original_size": total, "block_count": count}

    def decompress(self, compressed_data, output_path=None, *, progress=None):
        budget = self._budget()
        size = self._block_size()
        if output_path is not None:
            self._check_destination(compressed_data, output_path)
        with self._open_input(compressed_data) as source:
            tracker = ProgressTracker("decompress", progress, source)
            tracker.report()
            if output_path is None:
                destination = io.BytesIO()
                self._decompress_to_stream(source, destination, size, budget, tracker)
                tracker.report(done=True)
                return destination.getvalue()
            with atomic_binary_writer(
                    output_path, before_replace=self._finish(budget, tracker)) as destination:
                self._decompress_to_stream(source, destination, size, budget, tracker)
        return b""

    def get_engine_stats(self):
        with self.lock:
            recent = self.compression_history[-10:]
            return {
                "learning_cycles": 0,
                "total_compression_gain": 0.0,
                "adaptive_weights": {},
                "compression_history_count": len(self.compression_history),
                "recent_avg_ratio": sum(r.compression_ratio for r in recent) / len(recent) if recent else 0.0,
                "recent_avg_time": sum(r.processing_time for r in recent) / len(recent) if recent else 0.0,
                "model_cache_size": 0,
                "current_config": self.config.copy(),
                "codec": resolve_codec(self.config["codec"]),
                "adaptive_learning_enabled": False,
                "effective_workers": self.effective_workers,
            }

    def optimize_engine(self, target_metric="compression_ratio"):
        raise NotImplementedError("Experimental adaptive optimization is disabled")

    def save_state(self, filepath):
        """Persist configuration only; v2 has no learned state or pickle files."""
        with self.lock:
            config = GlobalConfig.from_mapping(self.config).to_dict()
            data = json.dumps({"version": 2, "config": config}).encode("utf-8")
            with atomic_binary_writer(filepath) as destination:
                destination.write(data)

    def load_state(self, filepath):
        with open(filepath, "rb") as source:
            data = source.read(65537)
        if len(data) > 65536:
            raise ValueError("State file is too large")
        state = json.loads(data)
        if not isinstance(state, dict) or state.get("version") != 2:
            raise ValueError("Unsupported state version")
        config = GlobalConfig.from_mapping(state["config"])
        with self.lock:
            self.config = asdict(config)
