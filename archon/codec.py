"""Incremental ARCHON v2 protocol objects and file-like access.

Any transport can carry ARCHON data with two zlib-style objects::

    compressor = Compressor("balanced")
    wire = compressor.compress(chunk) + ... + compressor.flush()

    decompressor = Decompressor()
    data = decompressor.decompress(wire_chunk) + ...
    decompressor.flush()  # raises if the archive is incomplete

They produce and accept standard v2 archives (docs/format-v2.rst), byte-identical
to ArchonEngine output for the same mode, codec and block size, and share the
container's sans-I/O parser, so every validation rule is identical. ``open``
gives gzip-like file objects; ``compress``/``decompress`` are one-shot helpers.
``codec`` is "auto" (zstd when available, else zlib), "zstd" or "zlib".

Integrity: decoded data is released block by block after its checksum and
codec stream are verified; the whole archive (footer checksum, counts, no trailing
bytes) is verified only once ``eof`` is True. Consumers must not treat output as
complete before ``flush()`` succeeds or a reader returns end of file.
"""

import builtins
import collections
import hashlib
import io
import os

from .core.archon_core import ArchonEngine, CompressionMode
from .core.entropy_coder import (
    EntropyCoder, decode_verified, default_block_size, encode_block, level_for, resolve_codec,
)
from .core.resource_limits import ResourceBudget, ResourceLimits
from .core.worker_pool import WorkerPool
from .format.container import ArchonContainer, _Encoder
from .utils.file_io import atomic_binary_writer

__all__ = [
    "ArchonFile", "Compressor", "Decompressor", "DEFAULT_BLOCK_SIZE", "MEDIA_TYPE",
    "compress", "compress_file", "decompress", "decompress_file", "open",
]

DEFAULT_BLOCK_SIZE = 1024 * 1024
MEDIA_TYPE = "application/vnd.archon"
MAX_WORKERS = ArchonEngine.MAX_WORKERS


def _validate_block_size(block_size, mode=None):
    if block_size is None:
        return default_block_size(mode, DEFAULT_BLOCK_SIZE)
    if type(block_size) is not int or not 1 <= block_size <= ArchonContainer.MAX_BLOCK_SIZE:
        raise ValueError("block_size must be between 1 and 8 MiB")
    return block_size


# Requests at least this large (payloads) are handed to the decoder without a
# copy: a view of immutable input, or the reassembly buffer itself.
_ZERO_COPY = 64 * 1024
_NO_INPUT = memoryview(b"")


def _bytes_view(data):
    if isinstance(data, str):
        raise TypeError("ARCHON codecs take bytes-like objects, not str")
    return memoryview(data).cast("B")


def _validate_workers(workers):
    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {MAX_WORKERS}")
    return workers


def _encode_record(block, level, codec="zlib"):
    # zlib, zstd and sha256 release the GIL, so worker threads encode in parallel.
    data, size, codec = encode_block(EntropyCoder(), block, level, codec)
    return data, size, codec, hashlib.sha256(data).digest()


class Compressor:
    """Push-style encoder: ``compress`` returns available archive bytes.

    Output is emitted per complete block, so memory stays bounded by one block
    plus the data passed to a single call. ``flush`` ends the archive;
    ``flush_block`` emits buffered input as a short block without ending it
    (low-latency streaming). ``workers`` > 1 encodes up to 2 x workers blocks
    in parallel threads; output stays byte-identical and in order, and
    ``compress`` may then return fewer bytes until later calls or a flush.
    ``metadata`` adds keys to the archive header (codec/mode/block_size win).
    ``codec`` is "auto" (lzma in boost mode, else zstd when available),
    "zstd", "zlib" or "lzma"; blocks that do not shrink are stored raw.
    ``block_size`` None means 1 MiB, or 8 MiB in boost mode.
    """

    def __init__(self, mode=CompressionMode.BALANCED, block_size=None, *,
                 workers=1, metadata=None, codec="auto"):
        self.mode = CompressionMode(mode)
        self.block_size = _validate_block_size(block_size, self.mode)
        self.workers = _validate_workers(workers)
        self.codec = resolve_codec(codec, self.mode)
        self._level = level_for(self.mode.value, self.codec)
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata must be a dict")
        header = dict(metadata or {})
        header.update({"codec": self.codec, "mode": self.mode.value, "block_size": self.block_size})
        self._encoder = _Encoder(header, chain=True)
        self._pending = bytearray()
        self._inflight = collections.deque()
        self._pool = None
        self._started = False
        self.finished = False
        self.input_bytes = self.output_bytes = 0

    def _header(self, parts):
        if not self._started:
            self._started = True
            parts.append(self._encoder.header())

    def _append(self, parts, record):
        data, size, codec, checksum = record
        parts.extend(self._encoder.block(
            data, size, codec, self._encoder.count, checksum=checksum, trusted=True))

    def _submit(self, parts, block):
        if self.workers == 1:
            self._append(parts, _encode_record(block, self._level, self.codec))
            return
        if self._pool is None:
            self._pool = WorkerPool(self.workers, thread_name_prefix="archon-encode")
        self._inflight.append(self._pool.submit(_encode_record, block, self._level, self.codec))
        while self._inflight and (len(self._inflight) > 2 * self.workers or self._inflight[0].done()):
            self._append(parts, self._inflight.popleft().result())

    def _drain(self, parts):
        while self._inflight:
            self._append(parts, self._inflight.popleft().result())

    def _output(self, parts):
        data = b"".join(parts)
        self.output_bytes += len(data)
        return data

    def compress(self, data):
        if self.finished:
            raise ValueError("Compressor already flushed")
        view = _bytes_view(data)
        parts = []
        self._header(parts)
        self.input_bytes += len(view)
        offset, size = 0, self.block_size
        if self._pending:
            offset = min(len(view), size - len(self._pending))
            self._pending += view[:offset]
            if len(self._pending) == size:
                self._submit(parts, bytes(self._pending))
                self._pending.clear()
        while len(view) - offset >= size:
            self._submit(parts, bytes(view[offset:offset + size]))
            offset += size
        self._pending += view[offset:]
        return self._output(parts)

    def flush_block(self):
        """Emit all buffered input now (a possibly short block); keep the archive open.

        Returns the header on the first call even if nothing is buffered.
        """
        if self.finished:
            raise ValueError("Compressor already flushed")
        parts = []
        self._header(parts)
        if self._pending:
            self._submit(parts, bytes(self._pending))
            self._pending.clear()
        self._drain(parts)
        return self._output(parts)

    def flush(self):
        """Encode the last partial block and the footer; the archive is complete."""
        head = self.flush_block()
        tail = self._output(list(self._encoder.footer()))
        self.finished = True
        self.close()
        return head + tail

    def close(self):
        """Release worker threads (flush does this); the archive is left unfinished."""
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    @property
    def blocks(self):
        return self._encoder.count


class Decompressor:
    """Push-style validating decoder with bounded buffering.

    Feed archive bytes in any chunking. ``iter_decompress`` yields each block
    once complete and verified (at most 8 MiB at a time); ``decompress`` joins
    them. Buffered input never exceeds one encoded block frame plus the bytes
    passed to the current call. ``limits`` applies ResourceLimits quotas
    (output bytes, blocks, time since construction). After any error the object
    is unusable. Bytes after the footer are rejected.

    ``workers`` > 1 verifies and decodes complete blocks in parallel threads
    (up to 2 x workers blocks held at a time, each at most 8 MiB encoded plus
    8 MiB decoded); output order is unchanged. By default every
    call still returns all the blocks its input completed (lowest latency, for
    live streams); bulk readers feeding small chunks pass ``wait=False`` so
    blocks still being decoded come out of a later call or ``flush()``.
    """

    def __init__(self, *, limits=None, workers=1):
        if limits is not None and not isinstance(limits, ResourceLimits):
            raise TypeError("limits must be ResourceLimits or None")
        self._budget = ResourceBudget(limits)
        self._coder = EntropyCoder()
        self.workers = _validate_workers(workers)
        self._pool = None
        self._inflight = collections.deque()
        self._buffer = bytearray()
        # Unread part of the last immutable input (bytes), read in place:
        # the logical stream is _buffer + _input[_pos:].
        self._input, self._pos = _NO_INPUT, 0
        self._error = None
        # Footer parsed and valid; eof waits until every queued block verified.
        self._at_footer, self._footer_summary = False, None
        self.eof = False
        self.metadata = None
        self.summary = None
        self.input_bytes = self.output_bytes = self.blocks = 0
        self._parser = self._parse()
        self._request = next(self._parser)

    def _parse(self):
        self.metadata, header = yield from ArchonContainer._header_parser()
        # Payload checksums are verified with decoding, possibly in a worker.
        return (yield from ArchonContainer._body_parser(header, verify=False))

    def _check(self):
        if self._error is not None:
            raise ValueError("Decompressor failed earlier: " + str(self._error)) from self._error

    def iter_decompress(self, data=b"", *, wait=True):
        """Buffer ``data`` now and return an iterator over newly complete blocks."""
        return (decoded for _info, decoded in self.iter_blocks(data, wait=wait) if decoded)

    def iter_blocks(self, data=b"", *, wait=True):
        """Like ``iter_decompress`` but yield ``(BlockInfo, bytes)`` for every
        verified block, empty ones included (live heartbeat and end markers);
        ``BlockInfo.block_id`` and ``.metadata`` describe the block."""
        self._check()
        view = _bytes_view(data)
        if len(view):
            if self.eof or self._at_footer:
                self._fail(ValueError("Trailing bytes after ARCHON footer"))
            self._absorb()
            if type(data) is bytes:
                self._input = view
            else:
                self._buffer += view
            self.input_bytes += len(view)
        return self._drain(wait)

    def decompress(self, data):
        return b"".join(self.iter_decompress(data))

    def flush(self):
        """Return pending output; raise unless the archive is complete and valid."""
        output = b"".join(decoded for _info, decoded in self._drain())
        if not self.eof:
            self._fail(ValueError("Truncated ARCHON v2 archive"))
        return output

    def _fail(self, error):
        self._error = error
        self._parser.close()
        self.close()
        raise error

    def close(self):
        """Release worker threads (done at the end of the archive and on errors)."""
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    def _absorb(self):
        """Buffer the unread end of the previous immutable input."""
        if self._pos < len(self._input):
            self._buffer += self._input[self._pos:]
        self._input, self._pos = _NO_INPUT, 0

    def _available(self):
        return len(self._buffer) + len(self._input) - self._pos

    def _take(self, size):
        buffered = len(self._buffer)
        if not buffered:
            start = self._pos
            self._pos += size
            part = self._input[start:self._pos]
            return part if size >= _ZERO_COPY else bytes(part)
        if buffered <= size:
            start = self._pos
            self._pos += size - buffered
            self._buffer += self._input[start:self._pos]
            if size >= _ZERO_COPY:
                data, self._buffer = self._buffer, bytearray()
                return data
        with memoryview(self._buffer) as view, view[:size] as part:
            data = bytes(part)
        del self._buffer[:size]
        return data

    def _submit(self, info, payload):
        args = (self._coder, payload, info.original_size, info.codec, info.checksum)
        if self.workers == 1:
            self._inflight.append((info, decode_verified(*args), None))
            return
        if self._pool is None:
            self._pool = WorkerPool(self.workers, thread_name_prefix="archon-decode")
        self._inflight.append((info, None, self._pool.submit(decode_verified, *args)))

    def _ready(self, wait):
        """Pop decoded blocks in order: finished ones, or all when ``wait``."""
        while self._inflight:
            info, decoded, future = self._inflight[0]
            if future is not None:
                if not (wait or future.done() or len(self._inflight) > 2 * self.workers):
                    return
                decoded = future.result()
            self._inflight.popleft()
            self._budget.check_time()
            self.blocks += 1
            self.output_bytes += len(decoded)
            yield info, decoded

    def _drain(self, wait=True):
        # Queued blocks are popped before they are yielded, so an abandoned
        # iterator never makes the next call decode or yield a block twice.
        try:
            while self._error is None and not self.eof:
                if self._at_footer:
                    # Queued blocks must verify before eof; this state also
                    # survives an iterator abandoned while they are yielded.
                    yield from self._ready(wait=True)
                    self.eof = True
                    self.summary = self._footer_summary
                    self.close()
                    return
                request = self._request
                if type(request) is int:
                    if self._available() < request:
                        break
                    reply = self._take(request)
                else:
                    info, payload = request
                    self._budget.check_block(info.original_size)
                    self._submit(info, payload)
                    del payload, request
                    reply = None
                try:
                    self._request = self._parser.send(reply)
                except StopIteration as stop:
                    if self._available():
                        raise ValueError("Trailing bytes after ARCHON footer") from None
                    self._input, self._pos = _NO_INPUT, 0
                    self._request = None
                    self._at_footer, self._footer_summary = True, stop.value
                    continue
                yield from self._ready(wait=False)
            yield from self._ready(wait=wait)
        except Exception as error:
            if self._error is None:
                self._fail(error)
            raise


class _DecompressReader(io.RawIOBase):
    def __init__(self, source, decompressor, chunk_size):
        self._source = source
        self._decompressor = decompressor
        self._chunk_size = chunk_size
        self._pending = memoryview(b"")
        self._chunks = self._decoded()

    def readable(self):
        return True

    def _decoded(self):
        while True:
            data = self._source.read(self._chunk_size)
            if not data:
                tail = self._decompressor.flush()
                if tail:
                    yield tail
                return
            yield from self._decompressor.iter_decompress(data, wait=False)

    def readinto(self, buffer):
        while not self._pending:
            chunk = next(self._chunks, None)
            if chunk is None:
                return 0
            self._pending = memoryview(chunk)
        with memoryview(buffer) as target, target.cast("B") as target:
            size = min(len(target), len(self._pending))
            target[:size] = self._pending[:size]
        self._pending = self._pending[size:]
        return size


class _Aborted(Exception):
    pass


class ArchonFile(io.BufferedIOBase):
    """Binary file object reading or writing an ARCHON archive incrementally.

    Reading verifies each block as it is returned and the whole archive when
    read() reaches end of file. Writing to a path publishes atomically on
    close(); leaving a ``with`` block by an exception (or calling abort())
    discards the output and keeps any existing destination. File objects passed
    in are not closed.
    """

    def __init__(self, file, mode="rb", *, compression=CompressionMode.BALANCED,
                 block_size=None, limits=None, chunk_size=64 * 1024,
                 codec="auto", workers=1):
        if mode not in ("r", "rb", "w", "wb"):
            raise ValueError(f"Invalid mode: {mode!r}")
        self._writing = mode.startswith("w")
        self.mode = "wb" if self._writing else "rb"
        self._owned = self._publisher = None
        if self._writing:
            self._compressor = Compressor(compression, block_size, workers=workers, codec=codec)
        else:
            self._decompressor = decompressor = Decompressor(limits=limits, workers=workers)
        if isinstance(file, (str, bytes, os.PathLike)):
            self.name = os.fsdecode(file)
            if self._writing:
                self._publisher = atomic_binary_writer(file)
                self._fp = self._publisher.__enter__()
            else:
                self._fp = self._owned = builtins.open(file, "rb")
        elif hasattr(file, "write" if self._writing else "read"):
            self._fp = file
            self.name = getattr(file, "name", None)
        else:
            raise TypeError("file must be a path or a binary file object")
        if not self._writing:
            self._reader = io.BufferedReader(
                _DecompressReader(self._fp, decompressor, chunk_size), chunk_size)

    def readable(self):
        return not self._writing

    def writable(self):
        return self._writing

    def seekable(self):
        return False

    def _check(self, writing):
        if self.closed:
            raise ValueError("I/O operation on closed ARCHON file")
        if writing != self._writing:
            raise io.UnsupportedOperation("not writable" if writing else "not readable")

    def read(self, size=-1):
        self._check(False)
        return self._reader.read(size)

    def read1(self, size=-1):
        self._check(False)
        return self._reader.read1(size)

    def readinto(self, buffer):
        self._check(False)
        return self._reader.readinto(buffer)

    def readline(self, size=-1):
        self._check(False)
        return self._reader.readline(size)

    def peek(self, size=0):
        self._check(False)
        return self._reader.peek(size)

    def _write_all(self, data):
        if data:
            ArchonContainer._write_all(self._fp, data)

    def write(self, data):
        self._check(True)
        view = _bytes_view(data)
        self._write_all(self._compressor.compress(view))
        return len(view)

    def flush(self):
        if not self.closed and self._writing and self._publisher is None:
            self._fp.flush()

    def abort(self):
        """Stop writing without completing the archive."""
        if self.closed:
            return
        try:
            if self._publisher is not None:
                error = _Aborted()
                self._publisher.__exit__(_Aborted, error, None)
        finally:
            self._close_owned()

    def _close_owned(self):
        try:
            worker = getattr(self, "_compressor" if self._writing else "_decompressor", None)
            if worker is not None:
                worker.close()
            if self._owned is not None:
                self._owned.close()
        finally:
            super().close()

    def close(self):
        if self.closed:
            return
        if not self._writing:
            self._close_owned()
            return
        try:
            self._write_all(self._compressor.flush())
            if self._publisher is None:
                self._fp.flush()
        except BaseException as error:
            if self._publisher is not None:
                self._publisher.__exit__(type(error), error, error.__traceback__)
            self._close_owned()
            raise
        try:
            if self._publisher is not None:
                self._publisher.__exit__(None, None, None)
        finally:
            self._close_owned()

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is not None and self._writing:
            self.abort()
        else:
            self.close()


class _ArchonTextFile(io.TextIOWrapper):
    """Text wrapper that keeps ArchonFile's abort-on-exception guarantee."""

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is not None and self.buffer.writable():
            self.buffer.abort()
        else:
            self.close()


def open(file, mode="rb", *, compression=CompressionMode.BALANCED,
         block_size=None, limits=None, encoding=None, errors=None, newline=None,
         codec="auto", workers=1):
    """Open an ARCHON archive like gzip.open: modes r, rb, rt, w, wb, wt.

    Text modes default to UTF-8. See ArchonFile for integrity and atomicity;
    ``workers`` threads encode or verify/decode blocks in parallel.
    """
    if mode not in ("r", "rb", "rt", "w", "wb", "wt"):
        raise ValueError(f"Invalid mode: {mode!r}")
    text = "t" in mode
    if not text and (encoding is not None or errors is not None or newline is not None):
        raise ValueError("encoding, errors and newline are only valid in text mode")
    binary = ArchonFile(file, mode[0] + "b", compression=compression,
                        block_size=block_size, limits=limits, codec=codec, workers=workers)
    if not text:
        return binary
    return _ArchonTextFile(binary, encoding or "utf-8", errors, newline)


def compress(data, mode=CompressionMode.BALANCED, *, block_size=None, workers=1,
             codec="auto"):
    """Return a complete archive for bytes-like ``data`` (``workers`` threads)."""
    compressor = Compressor(mode, block_size, workers=workers, codec=codec)
    return compressor.compress(data) + compressor.flush()


def decompress(data, *, limits=None, workers=1):
    """Return the original bytes of a complete, fully verified archive."""
    decompressor = Decompressor(limits=limits, workers=workers)
    output = decompressor.decompress(data)
    return output + decompressor.flush()


def _limits_config(limits):
    if limits is None:
        return {}
    if not isinstance(limits, ResourceLimits):
        raise TypeError("limits must be ResourceLimits or None")
    return {"max_output_bytes": limits.max_output_bytes, "max_blocks": limits.max_blocks,
            "max_processing_seconds": limits.max_processing_seconds}


def compress_file(source, destination, mode=CompressionMode.BALANCED, *,
                  block_size=None, workers=1, progress=None, codec="auto"):
    """Compress a file to an atomically published archive; return CompressionResult."""
    engine = ArchonEngine({"max_threads": workers, "codec": codec})
    return engine.compress(os.fspath(source), mode, os.fspath(destination), progress=progress,
                           block_size=_validate_block_size(block_size, mode))


def decompress_file(source, destination, *, workers=1, limits=None, progress=None):
    """Verify and restore an archive atomically; return the restored size."""
    engine = ArchonEngine({"max_threads": workers, **_limits_config(limits)})
    engine.decompress(os.fspath(source), os.fspath(destination), progress=progress)
    return os.path.getsize(destination)
