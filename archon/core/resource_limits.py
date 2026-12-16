"""Per-operation workload quotas, independent of archive framing.

Output bytes mean decompressed bytes processed, including discarded range
blocks, not compressed archive bytes. Compression uses only block/time limits.
Time limits are cooperative: checks cannot interrupt a single native zlib call
or blocking I/O. They run at block boundaries and around writes, including final
footer validation, before a successful file operation publishes its output.
"""

import math
import time
from dataclasses import dataclass


class LimitExceeded(ValueError):
    """An operation would exceed its configured resource budget."""


@dataclass(frozen=True)
class ResourceLimits:
    max_output_bytes: int | None = None
    max_blocks: int | None = None
    max_processing_seconds: float | None = None

    def __post_init__(self):
        for name in ("max_output_bytes", "max_blocks"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a nonnegative integer or None")
        seconds = self.max_processing_seconds
        if seconds is not None:
            try:
                valid = (type(seconds) in (int, float)
                         and seconds > 0 and math.isfinite(seconds))
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError("max_processing_seconds must be finite and positive or None")


class ResourceBudget:
    """Mutable counters for one operation; never shared between worker threads."""

    def __init__(self, limits: ResourceLimits | None = None):
        if limits is not None and not isinstance(limits, ResourceLimits):
            raise TypeError("limits must be ResourceLimits or None")
        self.limits = limits if limits is not None else ResourceLimits()
        seconds = self.limits.max_processing_seconds
        self.deadline = None if seconds is None else time.monotonic() + seconds
        self.processed_bytes = 0
        self.block_count = 0

    def check_time(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise LimitExceeded("max_processing_seconds exceeded")

    def check_block(self, original_size: int):
        """Reserve a complete block BEFORE decoding or writing any of its bytes."""
        if type(original_size) is not int or original_size < 0:
            raise ValueError("original_size must be a nonnegative integer")
        self.check_time()
        size = self.processed_bytes + original_size
        count = self.block_count + 1
        if self.limits.max_output_bytes is not None and size > self.limits.max_output_bytes:
            raise LimitExceeded("max_output_bytes exceeded")
        if self.limits.max_blocks is not None and count > self.limits.max_blocks:
            raise LimitExceeded("max_blocks exceeded")
        self.processed_bytes = size
        self.block_count = count
