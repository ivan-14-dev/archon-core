"""7z archives with the standard library only (lzma, zlib, bz2).

Covers what 7-Zip writes by default and its common options: LZMA, LZMA2,
Deflate, BZip2 and Copy, behind the branch filters (x86 BCJ, ARM, ARM Thumb,
PowerPC, SPARC, IA-64) or Delta; solid blocks, compressed headers, empty
files and folders, Windows attributes, Unix permissions and symbolic links.
Every CRC is checked. AES encryption, PPMd, BCJ2, Deflate64, ARM64 and split
volumes raise :class:`UnsupportedArchive`, so that the caller can hand the
archive to libarchive or 7-Zip.
"""

import bz2
import lzma
import re
import stat
import struct
import zlib

from .errors import ArchiveError, UnsupportedArchive
from .model import Entry

SIGNATURE = b"7z\xbc\xaf\x27\x1c"
_CHUNK = 1 << 20
_MAX_HEADER = 256 << 20

# Property ids (DOC/7zFormat.txt).
(_END, _HEADER, _ARCHIVE_PROPERTIES, _ADDITIONAL_STREAMS, _MAIN_STREAMS, _FILES_INFO, _PACK_INFO,
 _UNPACK_INFO, _SUBSTREAMS_INFO, _SIZE, _CRC, _FOLDER, _CODERS_UNPACK_SIZE, _NUM_UNPACK_STREAM,
 _EMPTY_STREAM, _EMPTY_FILE, _ANTI, _NAME, _CTIME, _ATIME, _MTIME, _WIN_ATTRIBUTES, _COMMENT,
 _ENCODED_HEADER, _START_POS, _DUMMY) = range(26)

_COPY, _DELTA, _LZMA, _LZMA2 = b"\x00", b"\x03", b"\x03\x01\x01", b"\x21"
_DEFLATE, _BZIP2, _X86 = b"\x04\x01\x08", b"\x04\x02\x02", b"\x03\x03\x01\x03"
_BRANCH = {_X86: lzma.FILTER_X86, b"\x03\x03\x02\x05": lzma.FILTER_POWERPC,
           b"\x03\x03\x04\x01": lzma.FILTER_IA64, b"\x03\x03\x05\x01": lzma.FILTER_ARM,
           b"\x03\x03\x07\x01": lzma.FILTER_ARMTHUMB, b"\x03\x03\x08\x05": lzma.FILTER_SPARC}
_AES = b"\x06\xf1\x07\x01"
_METHOD_NAMES = {_AES: "AES encryption", b"\x03\x04\x01": "PPMd", b"\x03\x03\x01\x1b": "BCJ2",
                 b"\x04\x01\x09": "Deflate64", b"\x0a": "ARM64", b"\x0b": "RISC-V",
                 b"\x04\xf7\x11\x01": "Zstandard"}
_FILETIME_EPOCH = 116444736000000000
_UNIX_EXTENSION = 0x8000
_DIRECTORY = 0x10


def _damaged(what="header"):
    return ArchiveError(f"damaged 7z archive ({what})")


class _Buffer:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def byte(self):
        if self.pos >= len(self.data):
            raise _damaged("truncated header")
        self.pos += 1
        return self.data[self.pos - 1]

    def take(self, count):
        if count < 0 or self.pos + count > len(self.data):
            raise _damaged("truncated header")
        self.pos += count
        return self.data[self.pos - count:self.pos]

    def number(self):
        first, mask, value = self.byte(), 0x80, 0
        for index in range(8):
            if not first & mask:
                return value | (first & (mask - 1)) << (8 * index)
            value |= self.byte() << (8 * index)
            mask >>= 1
        return value

    def count(self):
        """A number of items: each takes at least a bit of header."""
        value = self.number()
        if value > 8 * len(self.data) + 8:
            raise _damaged()
        return value

    def uint32(self):
        return struct.unpack("<I", self.take(4))[0]

    def uint64(self):
        return struct.unpack("<Q", self.take(8))[0]

    def bits(self, count):
        result, byte, mask = [], 0, 0
        for _ in range(count):
            if not mask:
                byte, mask = self.byte(), 0x80
            result.append(bool(byte & mask))
            mask >>= 1
        return result

    def defined(self, count):
        return [True] * count if self.byte() else self.bits(count)

    def digests(self, count):
        return [self.uint32() if present else None for present in self.defined(count)]


class _Coder:
    __slots__ = ("method", "inputs", "outputs", "properties")


class _Folder:
    def __init__(self):
        self.coders, self.bind_pairs, self.packed, self.unpack_sizes = [], [], [], []
        self.crc = None
        self.first_pack = 0
        self.substreams = 1
        self.sizes = self.crcs = None

    @property
    def unpack_size(self):
        bound = {output for _, output in self.bind_pairs}
        for index, size in enumerate(self.unpack_sizes):
            if index not in bound:
                return size
        raise _damaged()

    @property
    def encrypted(self):
        return any(coder.method == _AES for coder in self.coders)


class _Streams:
    def __init__(self):
        self.pack_pos, self.pack_sizes, self.folders = 0, [], []


def _read_folder(buffer):
    folder, inputs, outputs = _Folder(), 0, 0
    for _ in range(buffer.count()):
        flags = buffer.byte()
        if flags & 0x80:
            raise UnsupportedArchive("7z: alternative coder methods")
        coder = _Coder()
        coder.method = bytes(buffer.take(flags & 0x0F))
        coder.inputs, coder.outputs = (buffer.number(), buffer.number()) if flags & 0x10 else (1, 1)
        coder.properties = bytes(buffer.take(buffer.number())) if flags & 0x20 else b""
        folder.coders.append(coder)
        inputs += coder.inputs
        outputs += coder.outputs
    if not folder.coders or not 1 <= outputs <= 64 or inputs > 64:
        raise _damaged()
    folder.bind_pairs = [(buffer.number(), buffer.number()) for _ in range(outputs - 1)]
    packed = inputs - (outputs - 1)
    if packed < 1:
        raise _damaged()
    if packed == 1:
        bound = {stream for stream, _ in folder.bind_pairs}
        folder.packed = [stream for stream in range(inputs) if stream not in bound][:1]
        if not folder.packed:
            raise _damaged()
    else:
        folder.packed = [buffer.number() for _ in range(packed)]
    return folder


def _read_substreams(buffer, folders):
    kind = buffer.byte()
    if kind == _NUM_UNPACK_STREAM:
        for folder in folders:
            folder.substreams = buffer.count()
        kind = buffer.byte()
    for folder in folders:
        sizes = []
        if folder.substreams:
            if kind == _SIZE:
                sizes = [buffer.number() for _ in range(folder.substreams - 1)]
            elif folder.substreams > 1:
                raise _damaged()
            rest = folder.unpack_size - sum(sizes)
            if rest < 0:
                raise _damaged()
            sizes.append(rest)
        folder.sizes = sizes
    if kind == _SIZE:
        kind = buffer.byte()
    for folder in folders:
        known = folder.substreams == 1 and folder.crc is not None
        folder.crcs = [folder.crc] if known else [None] * folder.substreams
    while kind != _END:
        if kind != _CRC:
            raise _damaged()
        unknown = [folder for folder in folders if not (folder.substreams == 1 and folder.crc is not None)]
        digests = iter(buffer.digests(sum(folder.substreams for folder in unknown)))
        for folder in unknown:
            folder.crcs = [next(digests) for _ in range(folder.substreams)]
        kind = buffer.byte()


def _read_streams(buffer):
    streams = _Streams()
    kind = buffer.byte()
    if kind == _PACK_INFO:
        streams.pack_pos = buffer.number()
        count = buffer.count()
        kind = buffer.byte()
        while kind != _END:
            if kind == _SIZE:
                streams.pack_sizes = [buffer.number() for _ in range(count)]
            elif kind == _CRC:
                buffer.digests(count)
            else:
                raise _damaged()
            kind = buffer.byte()
        if len(streams.pack_sizes) != count:
            raise _damaged()
        kind = buffer.byte()
    if kind == _UNPACK_INFO:
        if buffer.byte() != _FOLDER:
            raise _damaged()
        count = buffer.count()
        if buffer.byte():
            raise UnsupportedArchive("7z: external folder data")
        streams.folders = [_read_folder(buffer) for _ in range(count)]
        if buffer.byte() != _CODERS_UNPACK_SIZE:
            raise _damaged()
        for folder in streams.folders:
            folder.unpack_sizes = [buffer.number() for _ in range(sum(coder.outputs for coder in folder.coders))]
        kind = buffer.byte()
        while kind != _END:
            if kind != _CRC:
                raise _damaged()
            for folder, crc in zip(streams.folders, buffer.digests(count)):
                folder.crc = crc
            kind = buffer.byte()
        kind = buffer.byte()
    if kind == _SUBSTREAMS_INFO:
        _read_substreams(buffer, streams.folders)
        kind = buffer.byte()
    if kind != _END:
        raise _damaged()
    first = 0
    for folder in streams.folders:
        folder.first_pack = first
        first += len(folder.packed)
        if folder.sizes is None:
            folder.sizes, folder.crcs = [folder.unpack_size], [folder.crc]
    if first > len(streams.pack_sizes):
        raise _damaged()
    return streams


def _unix_time(filetime):
    return (filetime - _FILETIME_EPOCH) / 1e7


def _read_files(buffer):
    count = buffer.count()
    names, empty_stream, empty_file, anti = None, [False] * count, [], []
    mtimes, attributes = [None] * count, [None] * count
    while True:
        kind = buffer.byte()
        if kind == _END:
            break
        data = _Buffer(buffer.take(buffer.number()))
        if kind == _EMPTY_STREAM:
            empty_stream = data.bits(count)
        elif kind == _EMPTY_FILE:
            empty_file = data.bits(sum(empty_stream))
        elif kind == _ANTI:
            anti = data.bits(sum(empty_stream))
        elif kind == _NAME:
            if data.byte():
                raise UnsupportedArchive("7z: external file names")
            names = bytes(data.take(len(data.data) - data.pos)).decode("utf-16-le", "replace").split("\x00")
        elif kind == _MTIME:
            defined = data.defined(count)
            if data.byte():
                raise UnsupportedArchive("7z: external times")
            mtimes = [_unix_time(data.uint64()) if present else None for present in defined]
        elif kind == _WIN_ATTRIBUTES:
            defined = data.defined(count)
            if data.byte():
                raise UnsupportedArchive("7z: external attributes")
            attributes = [data.uint32() if present else None for present in defined]
    if names is None or len(names) < count:
        raise _damaged("file names")
    entries, empty_index = [], 0
    for index in range(count):
        attribute, has_stream = attributes[index], not empty_stream[index]
        kind, mode, skip = "file", None, False
        if not has_stream:
            is_file = empty_file[empty_index] if empty_index < len(empty_file) else False
            skip = anti[empty_index] if empty_index < len(anti) else False
            empty_index += 1
            kind = "file" if is_file and not (attribute or 0) & _DIRECTORY else "dir"
        if attribute is not None and attribute & _UNIX_EXTENSION:
            unix = attribute >> 16
            if stat.S_ISLNK(unix) and has_stream:
                kind = "symlink"
            elif stat.S_ISDIR(unix):
                kind = "dir"
            elif not (stat.S_ISREG(unix) or stat.S_IFMT(unix) == 0):
                kind = "special"
            mode = stat.S_IMODE(unix)
        name = names[index].replace("\\", "/")
        size = 0 if kind == "file" and not has_stream else None
        entries.append((Entry(name, kind, size, mtimes[index], mode), has_stream, skip))
    return entries


def _lzma_filter(coder, size):
    cap = max(4096, min(size, 0xFFFFFFFF))
    properties = coder.properties
    if coder.method == _LZMA:
        if len(properties) < 5 or properties[0] >= 9 * 5 * 5:
            raise _damaged("LZMA properties")
        lclppb, dictionary = properties[0], struct.unpack("<I", properties[1:5])[0]
        return {"id": lzma.FILTER_LZMA1, "lc": lclppb % 9, "lp": lclppb // 9 % 5, "pb": lclppb // 45,
                "dict_size": max(4096, min(dictionary, cap))}
    if not properties or properties[0] > 40:
        raise _damaged("LZMA2 properties")
    bits = properties[0]
    dictionary = 0xFFFFFFFF if bits == 40 else (2 | bits & 1) << (bits // 2 + 11)
    return {"id": lzma.FILTER_LZMA2, "dict_size": max(4096, min(dictionary, cap))}


def _branch_filter(coder):
    if coder.method == _DELTA:
        return {"id": lzma.FILTER_DELTA, "dist": (coder.properties[0] if coder.properties else 0) + 1}
    options = {"id": _BRANCH[coder.method]}
    if len(coder.properties) == 4:
        options["start_offset"] = struct.unpack("<I", coder.properties)[0]
    return options


def _lzma_stage(chunks, filters):
    decoder = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=filters)
    for chunk in chunks:
        if decoder.eof:
            return
        output = decoder.decompress(chunk, _CHUNK)
        while True:
            if output:
                yield output
            if decoder.eof or decoder.needs_input:
                break
            output = decoder.decompress(b"", _CHUNK)


def _deflate_stage(chunks):
    decoder = zlib.decompressobj(-15)
    for chunk in chunks:
        while chunk and not decoder.eof:
            output = decoder.decompress(chunk, _CHUNK)
            if output:
                yield output
            chunk = decoder.unconsumed_tail
    tail = decoder.flush()
    if tail:
        yield tail


def _bzip2_stage(chunks):
    decoder = bz2.BZ2Decompressor()
    for chunk in chunks:
        while True:
            if decoder.eof:
                chunk, decoder = decoder.unused_data + chunk, bz2.BZ2Decompressor()
                if not chunk:
                    break
            if decoder.needs_input and not chunk:
                break
            output = decoder.decompress(chunk, _CHUNK)
            chunk = b""
            if output:
                yield output


_OPCODE = re.compile(rb"[\xe8\xe9]")
_ALLOWED = (True, True, True, False, True, False, False, False)
_BIT_NUMBER = (0, 1, 2, 2, 3, 3, 3, 3)


def _x86_stage(chunks):
    """The x86 BCJ decoder of liblzma (simple/x86.c). liblzma keeps the last
    bytes of a raw LZMA stream without end marker, hence this copy."""
    mask, previous, position, pending = 0, 0xFFFFFFFB, 0, b""
    for chunk in chunks:
        data = bytearray(pending + chunk)
        size = len(data)
        index = 0
        if size >= 5:
            if (position - previous) & 0xFFFFFFFF > 5:
                previous = (position - 5) & 0xFFFFFFFF
            limit = size - 5
            while index <= limit:
                match = _OPCODE.search(data, index, limit + 1)
                if match is None:
                    index = limit + 1
                    break
                index = match.start()
                offset = (position + index - previous) & 0xFFFFFFFF
                previous = (position + index) & 0xFFFFFFFF
                if offset > 5:
                    mask = 0
                else:
                    for _ in range(offset):
                        mask = (mask & 0x77) << 1
                byte = data[index + 4]
                if byte in (0, 0xFF) and _ALLOWED[(mask >> 1) & 7] and (mask >> 1) < 0x10:
                    source = byte << 24 | data[index + 3] << 16 | data[index + 2] << 8 | data[index + 1]
                    while True:
                        target = (source - (position + index + 5)) & 0xFFFFFFFF
                        if not mask:
                            break
                        shift = 24 - _BIT_NUMBER[mask >> 1] * 8
                        if (target >> shift) & 0xFF not in (0, 0xFF):
                            break
                        source = target ^ ((1 << (shift + 8)) - 1)
                    data[index + 4] = 0xFF if target >> 24 & 1 else 0
                    data[index + 3] = target >> 16 & 0xFF
                    data[index + 2] = target >> 8 & 0xFF
                    data[index + 1] = target & 0xFF
                    index += 5
                    mask = 0
                else:
                    index += 1
                    mask |= 1
                    if byte in (0, 0xFF):
                        mask |= 0x10
        position = (position + index) & 0xFFFFFFFF
        pending = bytes(data[index:])
        if index:
            yield bytes(data[:index])
    if pending:
        yield pending


def _method_name(method):
    return _METHOD_NAMES.get(method, f"method {method.hex()}")


def _chain(folder):
    """Coders from the folder output back to its packed stream."""
    if len(folder.packed) != 1 or any(coder.inputs != 1 or coder.outputs != 1 for coder in folder.coders):
        complex_coder = next((coder for coder in folder.coders if coder.inputs != 1 or coder.outputs != 1),
                             folder.coders[0])
        raise UnsupportedArchive(f"7z: {_method_name(complex_coder.method)}")
    bound = {output for _, output in folder.bind_pairs}
    current = next(index for index in range(len(folder.coders)) if index not in bound)
    chain, seen = [], set()
    while True:
        if current in seen or current >= len(folder.coders):
            raise _damaged()
        seen.add(current)
        chain.append(folder.coders[current])
        feeders = [output for stream, output in folder.bind_pairs if stream == current]
        if not feeders:
            return chain
        current = feeders[0]


def _pipeline(chain, source, size):
    for coder in chain:
        if coder.method == _AES:
            raise UnsupportedArchive("7z: encrypted (AES)")
        if not (coder.method in (_COPY, _DELTA, _LZMA, _LZMA2, _DEFLATE, _BZIP2) or coder.method in _BRANCH):
            raise UnsupportedArchive(f"7z: {_method_name(coder.method)}")
    stages = list(reversed(chain))
    first, rest = stages[0], stages[1:]
    if first.method in (_LZMA, _LZMA2):
        filters = []
        while rest and (rest[0].method in _BRANCH or rest[0].method == _DELTA):
            filters.insert(0, _branch_filter(rest.pop(0)))
        if first.method == _LZMA and any(options["id"] != lzma.FILTER_DELTA for options in filters):
            # Without an end marker liblzma holds the branch filter's last bytes.
            if [options["id"] for options in filters] != [lzma.FILTER_X86] or "start_offset" in filters[0]:
                raise UnsupportedArchive("7z: LZMA behind a branch filter other than x86")
            stream = _x86_stage(_lzma_stage(source, [_lzma_filter(first, size)]))
        else:
            stream = _lzma_stage(source, filters + [_lzma_filter(first, size)])
    elif first.method == _DEFLATE:
        stream = _deflate_stage(source)
    elif first.method == _BZIP2:
        stream = _bzip2_stage(source)
    elif first.method == _COPY:
        stream = source
    else:
        raise UnsupportedArchive(f"7z: {_method_name(first.method)} on packed data")
    for coder in rest:
        if coder.method == _X86 and not coder.properties:
            stream = _x86_stage(stream)
        elif coder.method != _COPY:
            raise UnsupportedArchive(f"7z: {_method_name(coder.method)} after {_method_name(first.method)}")
    return stream


def _exactly(chunks, size):
    remaining = size
    for chunk in chunks:
        if len(chunk) >= remaining:
            if remaining:
                yield chunk[:remaining]
            return
        remaining -= len(chunk)
        yield chunk
    if remaining:
        raise _damaged("truncated data")


class _Splitter:
    def __init__(self, chunks):
        self.chunks, self.buffer = chunks, b""

    def take(self, size, crc, name):
        remaining, checksum = size, 0
        while remaining:
            if not self.buffer:
                self.buffer = next(self.chunks, b"")
                if not self.buffer:
                    raise _damaged("truncated data")
            piece = self.buffer[:remaining]
            self.buffer = self.buffer[len(piece):]
            remaining -= len(piece)
            checksum = zlib.crc32(piece, checksum)
            yield piece
        if crc is not None and checksum != crc:
            raise ArchiveError(f"damaged 7z archive: CRC mismatch for {name}")


class SevenZip:
    """A 7z archive opened from a binary file object; ``progress(done)``
    receives the number of archive bytes read so far."""

    def __init__(self, file, size, progress=None):
        self.file, self.size, self.progress, self.read_bytes = file, size, progress, 0
        file.seek(0)
        start = file.read(32)
        if len(start) < 32 or start[:6] != SIGNATURE:
            raise ArchiveError("not a 7z archive")
        if start[6] != 0:
            raise UnsupportedArchive(f"7z format version {start[6]}.{start[7]}")
        if zlib.crc32(start[12:32]) != struct.unpack("<I", start[8:12])[0]:
            raise _damaged("start header CRC")
        offset, length, crc = struct.unpack("<QQI", start[12:32])
        self.streams, self.files = _Streams(), []
        if not length:
            return
        if 32 + offset + length > size:
            raise ArchiveError("incomplete 7z archive (truncated, or one volume of a split set)")
        if length > _MAX_HEADER:
            raise UnsupportedArchive("7z: header too large")
        file.seek(32 + offset)
        data = file.read(length)
        if zlib.crc32(data) != crc:
            raise _damaged("header CRC")
        buffer = _Buffer(data)
        kind = buffer.byte()
        while kind == _ENCODED_HEADER:
            streams = _read_streams(buffer)
            if any(folder.encrypted for folder in streams.folders):
                raise UnsupportedArchive("7z: encrypted file names (AES)")
            if sum(folder.unpack_size for folder in streams.folders) > _MAX_HEADER:
                raise UnsupportedArchive("7z: header too large")
            parts = []
            for index, folder in enumerate(streams.folders):
                decoded = b"".join(self._folder_chunks(streams, index, count=False))
                if folder.crc is not None and zlib.crc32(decoded) != folder.crc:
                    raise _damaged("header CRC")
                parts.append(decoded)
            buffer = _Buffer(b"".join(parts))
            kind = buffer.byte()
        if kind != _HEADER:
            raise _damaged()
        kind = buffer.byte()
        if kind == _ARCHIVE_PROPERTIES:
            while buffer.byte():
                buffer.take(buffer.number())
            kind = buffer.byte()
        if kind == _ADDITIONAL_STREAMS:
            _read_streams(buffer)
            kind = buffer.byte()
        if kind == _MAIN_STREAMS:
            self.streams = _read_streams(buffer)
            kind = buffer.byte()
        if kind == _FILES_INFO:
            self.files = _read_files(buffer)
            kind = buffer.byte()
        if kind != _END:
            raise _damaged()
        sizes = [(index, size, crc) for index, folder in enumerate(self.streams.folders)
                 for size, crc in zip(folder.sizes, folder.crcs)]
        if sum(has_stream for _, has_stream, _ in self.files) != len(sizes):
            raise _damaged("file count")
        streams = iter(sizes)
        files = []
        for entry, has_stream, skip in self.files:
            if has_stream:
                folder, size, crc = next(streams)
                encrypted = self.streams.folders[folder].encrypted
                entry = Entry(entry.name, entry.kind, size, entry.mtime, entry.mode, encrypted=encrypted)
                files.append((entry, (folder, size, crc), skip))
            else:
                files.append((entry, None, skip))
        self.files = files

    def entries(self):
        return [entry for entry, _, skip in self.files if not skip]

    def _folder_chunks(self, streams, index, count=True):
        folder = streams.folders[index]
        chain = _chain(folder)
        start = 32 + streams.pack_pos + sum(streams.pack_sizes[:folder.first_pack])
        length = streams.pack_sizes[folder.first_pack]
        if start + length > self.size:
            raise ArchiveError("incomplete 7z archive (truncated, or one volume of a split set)")
        return _exactly(_pipeline(chain, self._packed(start, length, count), folder.unpack_size),
                        folder.unpack_size)

    def _packed(self, start, length, count):
        position, remaining = start, length
        while remaining:
            self.file.seek(position)
            chunk = self.file.read(min(_CHUNK, remaining))
            if not chunk:
                raise ArchiveError("incomplete 7z archive")
            position += len(chunk)
            remaining -= len(chunk)
            if count:
                self.read_bytes += len(chunk)
                if self.progress is not None:
                    self.progress(self.read_bytes)
            yield chunk

    def read(self):
        """Yield ``(entry, chunks)`` in archive order; ``chunks`` (None for
        folders) must be consumed before the next entry is requested."""
        splitter, current = None, None
        for entry, location, skip in self.files:
            if location is None:
                if not skip:
                    yield entry, None if entry.kind != "file" else iter(())
                continue
            folder, size, crc = location
            if folder != current:
                if splitter is not None:
                    for _ in splitter.chunks:
                        pass
                splitter, current = _Splitter(self._folder_chunks(self.streams, folder)), folder
            data = splitter.take(size, crc, entry.name)
            if skip:
                for _ in data:
                    pass
                continue
            if entry.kind == "symlink":
                target = b"".join(data).decode("utf-8", "replace")
                yield Entry(entry.name, "symlink", None, entry.mtime, entry.mode, link=target), None
                continue
            yield entry, data
            for _ in data:
                pass
