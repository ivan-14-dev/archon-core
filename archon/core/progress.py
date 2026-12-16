"""Progress snapshots for compression and decompression.

Callbacks run synchronously at block boundaries in the calling thread. The
final ``done=True`` snapshot is sent once all data is written and verified,
just before a file destination is atomically published. An exception raised by
a callback, including for that final snapshot, aborts the operation like any
other failure: atomic file destinations are preserved and staging files removed.
"""

import os
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Progress:
    """``input_bytes`` are consumed source bytes: the original data when
    compressing, archive bytes when decompressing. ``total_input_bytes`` is
    None when the source size cannot be known (pipes, non-seekable streams).
    """

    operation: str
    input_bytes: int
    output_bytes: int
    blocks: int
    total_input_bytes: int | None
    elapsed: float
    done: bool = False

    @property
    def fraction(self) -> float | None:
        if self.done:
            return 1.0
        if self.total_input_bytes is None:
            return None
        if self.total_input_bytes == 0:
            return 0.0
        return min(1.0, self.input_bytes / self.total_input_bytes)

    @property
    def input_rate(self) -> float:
        return self.input_bytes / self.elapsed if self.elapsed > 0 else 0.0

    @property
    def output_rate(self) -> float:
        return self.output_bytes / self.elapsed if self.elapsed > 0 else 0.0

    @property
    def eta(self) -> float | None:
        """Estimated seconds remaining, or None when it cannot be estimated."""
        if self.done:
            return 0.0
        if self.total_input_bytes is None or self.input_rate <= 0:
            return None
        return max(0, self.total_input_bytes - self.input_bytes) / self.input_rate


def stream_remaining_size(stream):
    """Bytes left in a seekable stream, restoring its position; else None."""
    try:
        if not stream.seekable():
            return None
        position = stream.tell()
        end = stream.seek(0, os.SEEK_END)
        stream.seek(position)
    except (AttributeError, OSError, ValueError):
        return None
    if type(position) is not int or type(end) is not int:
        return None
    return max(0, end - position)


class ProgressTracker:
    """Accumulates counters; does nothing at all when ``callback`` is None."""

    def __init__(self, operation, callback=None, source=None):
        if callback is not None and not callable(callback):
            raise TypeError("progress must be callable or None")
        self.operation = operation
        self.callback = callback
        self.input_bytes = self.output_bytes = self.blocks = 0
        self.total = None
        self.started = None
        if callback is not None:
            self.total = None if source is None else stream_remaining_size(source)
            self.started = time.perf_counter()

    @property
    def enabled(self):
        return self.callback is not None

    def add(self, input_bytes=0, output_bytes=0, blocks=0):
        self.input_bytes += input_bytes
        self.output_bytes += output_bytes
        self.blocks += blocks

    def report(self, done=False):
        if self.callback is None:
            return
        self.callback(Progress(
            self.operation, self.input_bytes, self.output_bytes, self.blocks,
            self.total, time.perf_counter() - self.started, done,
        ))


class CountingReader:
    """Counts bytes read from an archive source for decompression progress."""

    def __init__(self, stream, tracker):
        self.stream = stream
        self.tracker = tracker

    def read(self, size=-1):
        data = self.stream.read(size)
        if isinstance(data, bytes):
            self.tracker.add(input_bytes=len(data))
        return data
