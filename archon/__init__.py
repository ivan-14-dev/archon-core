"""ARCHON lossless block compression: library, incremental protocol objects,
CLI, embeddable WSGI service (archon.web) and HTTP client (archon.client).

Research modules are deliberately not imported.
"""

from archon.codec import (
    DEFAULT_BLOCK_SIZE, MEDIA_TYPE, ArchonFile, Compressor, Decompressor, compress,
    compress_file, decompress, decompress_file, open,
)
from archon.config.archon_config import ConfigManager, GlobalConfig
from archon.core.archon_core import ArchonEngine, CompressionMode, CompressionResult
from archon.core.progress import Progress
from archon.core.resource_limits import LimitExceeded, ResourceLimits

__version__ = "2.6.0"

__all__ = [
    "ArchonEngine",
    "ArchonFile",
    "CompressionMode",
    "CompressionResult",
    "Compressor",
    "ConfigManager",
    "DEFAULT_BLOCK_SIZE",
    "Decompressor",
    "GlobalConfig",
    "LimitExceeded",
    "MEDIA_TYPE",
    "Progress",
    "ResourceLimits",
    "compress",
    "compress_file",
    "decompress",
    "decompress_file",
    "open",
]
