"""Bounded sequential access to real ARCHON container blocks.

Offsets and sizes refer to decompressed bytes. Random access rescans the archive
instead of retaining an unbounded in-memory index.
"""

import hashlib
import os
import threading
from dataclasses import dataclass
from enum import Enum
from typing import BinaryIO, Iterator, Optional

from ..format.container import ArchonContainer
from ..utils.file_io import atomic_binary_writer


MAX_STREAM_BLOCK_SIZE = ArchonContainer.MAX_BLOCK_SIZE


def validate_block_size(block_size: int) -> int:
    if type(block_size) is not int or not 0 < block_size <= MAX_STREAM_BLOCK_SIZE:
        raise ValueError(f"block_size must be between 1 and {MAX_STREAM_BLOCK_SIZE}")
    return block_size


class StreamMode(Enum):
    SEQUENTIAL = "sequential"
    RANDOM_ACCESS = "random_access"
    BUFFERED = "buffered"


@dataclass
class StreamBlock:
    block_id: int
    data: bytes
    offset: int
    size: int
    compressed_size: int
    checksum: str
    metadata: dict


class ArchonStreamIO:
    def __init__(self, block_size: int = 4096, mode: StreamMode = StreamMode.SEQUENTIAL):
        self.block_size = validate_block_size(block_size)
        self.mode = mode
        self.current_position = 0
        self.file_handle: Optional[BinaryIO] = None
        self.lock = threading.RLock()
        self.block_cache = {}
        self.max_cache_blocks = 0
        self._iterator = None
        self._pending = None

    def _blocks(self):
        offset = 0
        for block_id, (data, size, codec) in enumerate(
            ArchonContainer.iter_blocks(self.file_handle)
        ):
            yield StreamBlock(
                block_id, data, offset, size, len(data),
                hashlib.sha256(data).hexdigest(),
                {"position": offset, "coder": codec},
            )
            offset += size

    def open_stream(self, file_path: str) -> bool:
        self.close_stream()
        self.file_handle = open(file_path, "rb")
        self._iterator = self._blocks()
        return True

    def close_stream(self):
        if self.file_handle is not None:
            self.file_handle.close()
        self.file_handle = None
        self._iterator = None
        self._pending = None
        self.current_position = 0
        self.block_cache.clear()

    def read_next_block(self) -> Optional[StreamBlock]:
        """Read an encoded block; after seek, metadata includes skip_bytes."""
        if self.file_handle is None:
            raise ValueError("stream is not open")
        block = self._pending
        self._pending = None
        if block is None:
            block = next(self._iterator, None)
        if block is not None:
            self.current_position = block.offset + block.size
        return block

    def stream_read(self, file_path: str, block_size: Optional[int] = None) -> Iterator[StreamBlock]:
        """Yield actual archive blocks (block_size does not split encoded data)."""
        if block_size is not None:
            self.block_size = validate_block_size(block_size)
        self.open_stream(file_path)
        try:
            while True:
                block = self.read_next_block()
                if block is None:
                    break
                yield block
        finally:
            self.close_stream()

    def stream_read_block(self, block_id: int) -> Optional[StreamBlock]:
        """Rescan and validate the complete container to retrieve one block."""
        if type(block_id) is not int or block_id < 0:
            raise ValueError("block_id must be nonnegative")
        with self.lock:
            if self.file_handle is None:
                raise ValueError("stream is not open")
            self.file_handle.seek(0)
            self._iterator = self._blocks()
            self._pending = None
            selected = None
            for block in self._iterator:
                if block.block_id == block_id:
                    selected = block
                self.current_position = block.offset + block.size
            return selected

    def stream_write(self, data_gen: Iterator[bytes], output_file: str) -> bool:
        """Write transactionally; iterator errors leave an existing output intact."""
        with atomic_binary_writer(output_file) as output:
            for data in data_gen:
                output.write(data)
        return True

    def seek(self, position: int) -> bool:
        """Seek by decompressed offset, scanning from the start in bounded RAM.

        The next read returns the containing *encoded* block with skip_bytes in
        its metadata. Seeking beyond EOF positions at EOF. Only exhausting the
        subsequent reads validates the remaining container.
        """
        if type(position) is not int or position < 0:
            raise ValueError("position must be nonnegative")
        with self.lock:
            if self.file_handle is None:
                raise ValueError("stream is not open")
            self.file_handle.seek(0)
            self._iterator = self._blocks()
            self._pending = None
            for block in self._iterator:
                if block.offset + block.size > position:
                    block.metadata["skip_bytes"] = position - block.offset
                    self._pending = block
                    break
            self.current_position = position
            return True

    def get_file_info(self, file_path: str) -> dict:
        count = size = 0
        with open(file_path, "rb") as source:
            for _, original_size, _ in ArchonContainer.iter_blocks(source):
                count += 1
                size += original_size
        return {
            "file_size": os.path.getsize(file_path),
            "original_size": size,
            "block_size": self.block_size,
            "block_count": count,
            "compressed": True,
        }

    def get_stream_stats(self) -> dict:
        return {
            "block_size": self.block_size,
            "current_position": self.current_position,
            "cache_size": 0,
            "max_cache_blocks": 0,
            "mode": self.mode.value,
        }
