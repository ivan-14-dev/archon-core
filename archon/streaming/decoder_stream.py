"""Strict, bounded decompression of ARCHON container blocks."""

import time
from dataclasses import dataclass
from typing import Iterator, Tuple

from ..core.entropy_coder import EntropyCoder
from ..core.resource_limits import ResourceBudget, ResourceLimits
from .stream_io import StreamBlock, ArchonStreamIO


@dataclass
class DecodedBlock:
    block_id: int
    original_data: bytes
    decompressed_data: bytes
    decompression_time: float
    metadata: dict


class ArchonStreamDecoder:
    def __init__(self, memory_limit_mb: int = 100, limits: ResourceLimits | None = None):
        if memory_limit_mb <= 0:
            raise ValueError("memory_limit_mb must be positive")
        self.memory_limit = memory_limit_mb * 1024 * 1024
        self.coder = EntropyCoder()
        if limits is not None and not isinstance(limits, ResourceLimits):
            raise TypeError("limits must be ResourceLimits or None")
        self.limits = limits
        self.reset_stats()

    def decode_block(self, compressed_block: StreamBlock,
                     budget: ResourceBudget | None = None) -> DecodedBlock:
        budget = ResourceBudget(self.limits) if budget is None else budget
        budget.check_block(compressed_block.size)
        if compressed_block.size + len(compressed_block.data) > self.memory_limit:
            raise ValueError("block exceeds decoder memory limit")
        start = time.perf_counter()
        data = self.coder.decode(
            compressed_block.data, compressed_block.size, compressed_block.metadata
        )
        budget.check_time()
        duration = time.perf_counter() - start
        skip = compressed_block.metadata.get("skip_bytes", 0)
        block = DecodedBlock(
            compressed_block.block_id, compressed_block.data, data[skip:], duration,
            {
                "compressed_size": len(compressed_block.data),
                "decompressed_size": len(data),
                "compression_ratio": len(compressed_block.data) / len(data) if data else 0,
                "offset": compressed_block.offset + skip,
            },
        )
        self._update_stats(block, duration)
        return block

    def decode_stream(self, file_path: str, block_size: int = 4096) -> Iterator[DecodedBlock]:
        """Decode with a fresh budget; exhaust the iterator to validate the footer."""
        budget = ResourceBudget(self.limits)
        budget.check_time()
        source = ArchonStreamIO(block_size)
        records = source.stream_read(file_path)
        try:
            for block in records:
                yield self.decode_block(block, budget)
                budget.check_time()
            budget.check_time()
        finally:
            records.close()

    def decode_range(self, file_path: str, start_block: int, end_block: int,
                     block_size: int = 4096) -> Iterator[DecodedBlock]:
        """Yield block IDs in the inclusive range, validating the entire archive."""
        if (type(start_block) is not int or type(end_block) is not int
                or start_block < 0 or end_block < start_block):
            raise ValueError("invalid block range")
        for block in self.decode_stream(file_path, block_size):
            if start_block <= block.block_id <= end_block:
                yield block

    def progressive_decode(self, file_path: str, quality_levels: int = 3) -> Iterator[Tuple[int, bytes]]:
        raise NotImplementedError("lossless ARCHON archives do not have quality levels")

    def _update_stats(self, block: DecodedBlock, duration: float):
        stats = self.decompression_stats
        stats["blocks_processed"] += 1
        stats["total_decompression_time"] += duration
        n = stats["blocks_processed"]
        stats["average_ratio"] += (block.metadata["compression_ratio"] - stats["average_ratio"]) / n
        # The decoder does not retain blocks. This is the latest working block,
        # not cumulative bytes processed.
        self.current_memory_usage = len(block.original_data) + len(block.decompressed_data)

    def get_decoder_stats(self) -> dict:
        stats = self.decompression_stats.copy()
        stats["avg_decompression_time"] = (
            stats["total_decompression_time"] / stats["blocks_processed"]
            if stats["blocks_processed"] else 0
        )
        stats["current_memory_usage_mb"] = self.current_memory_usage / (1024 * 1024)
        stats["memory_limit_mb"] = self.memory_limit / (1024 * 1024)
        return stats

    def reset_stats(self):
        self.decompression_stats = {
            "blocks_processed": 0,
            "total_decompression_time": 0.0,
            "average_ratio": 0.0,
        }
        self.current_memory_usage = 0
