"""Foreign archives: list, test and extract .zip, .rar, .7z, .tar.*, .gz...

ARCHON's own files (``.archon``) go through :mod:`archon.format`; this
package opens what other tools make. Backends are tried in order:

1. built in, pure Python: zip (stored, deflate, bzip2, lzma, zstd on
   Python >= 3.14; ZipCrypto passwords), tar (plain, gz, bz2, xz, zst,
   lzma), single gz/bz2/xz/zst/lzma files and 7z (LZMA, LZMA2, Deflate,
   BZip2, Copy, BCJ/ARM/PPC/SPARC/Delta filters);
2. libarchive, when the system has it (macOS and Windows 10+ always do):
   rar and rar5, every 7z method, AES zip, cab, iso, xar, cpio, ar, lha...;
3. external tools: 7-Zip (``7zz``/``7z``), ``unrar``, ``unar``, ``bsdtar``,
   needed for encrypted rar and 7z.

Built-in and libarchive entries are written by ARCHON itself into a hidden
staging folder next to the destination: names with ``..`` are refused,
absolute names are made relative, links may only point inside the result,
special files are skipped. A single top-level entry is published as is;
several are wrapped in a folder named after the archive.
"""

import bisect
import bz2
import errno
import gzip
import io
import lzma
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import libarchive, tools
from .errors import ArchiveError, PasswordRequired, UnsafeArchive, UnsupportedArchive
from .model import Entry
from .sevenzip import SIGNATURE as _SEVENZIP, SevenZip

try:
    from compression import zstd as _zstd
except ImportError:
    try:
        from backports import zstd as _zstd
    except ImportError:
        _zstd = None

__all__ = [
    "ArchiveError", "Entry", "Extraction", "Listing", "PasswordRequired", "UnsafeArchive",
    "UnsupportedArchive", "archive_stem", "backends", "describe", "detect", "entries", "extract",
    "is_archive_name", "test", "volumes",
]

_CHUNK = 1 << 20
_REPORT = 1 << 20
_PEEK = 2 << 20
_WINDOWS = sys.platform == "win32"
_ARCHON = b"ARCHON\x00\x02"

FORMATS = {
    "zip": "ZIP", "rar": "RAR", "7z": "7z", "tar": "tar",
    "tar.gz": "tar + gzip", "tar.bz2": "tar + bzip2", "tar.xz": "tar + xz",
    "tar.zst": "tar + zstd", "tar.lzma": "tar + lzma",
    "gz": "gzip", "bz2": "bzip2", "xz": "xz", "zst": "zstd", "lzma": "lzma",
    "Z": "compress (.Z)", "lz4": "LZ4", "cab": "Microsoft Cabinet", "iso": "ISO 9660",
    "xar": "xar", "cpio": "cpio", "ar": "ar", "lha": "LHA", "arj": "ARJ", "rpm": "RPM",
}
_TAR = {"tar", "tar.gz", "tar.bz2", "tar.xz", "tar.zst", "tar.lzma"}
_SINGLE = {"gz", "bz2", "xz", "zst", "lzma"}
_BUILTIN = {"zip", "7z"} | _TAR | _SINGLE

# Longest first: the part removed to name the result.
_SUFFIXES = (
    ".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tar.lzma", ".tar.lz4", ".tar.z",
    ".tgz", ".tbz2", ".tbz", ".txz", ".tzst", ".tlz", ".taz",
    ".zip", ".rar", ".7z", ".tar", ".cab", ".iso", ".xar", ".cpio", ".lzh", ".lha", ".arj", ".rpm",
    ".gz", ".bz2", ".xz", ".zst", ".lzma", ".lz4", ".z",
)


def is_archive_name(name):
    """Whether ``name`` looks like a foreign archive by its extension alone
    (never ``.docx``, ``.jar``, ``.deb``... which are zip or ar inside)."""
    lowered = os.path.basename(os.fspath(name)).lower()
    if lowered.endswith(".archon"):
        return False
    if lowered.endswith(_SUFFIXES):
        return True
    return _volume(lowered) is not None


def _volume(lowered):
    """The archive part of a split set name (``x.part1.rar``, ``x.7z.001``)."""
    stem, dot, last = lowered.rpartition(".")
    if dot and last.isdigit() and len(last) == 3 and stem.endswith((".7z", ".zip", ".rar")):
        return stem
    if dot and last == "rar":
        base, dot, part = stem.rpartition(".")
        if dot and part.startswith("part") and part[4:].isdigit():
            return f"{base}.rar"
    return None


def volumes(path):
    """Every volume of the set ``path`` belongs to, first one first
    (``x.part1.rar``... ``x.rar`` + ``x.r00``... ``x.7z.001``...);
    ``[path]`` for an ordinary archive. Any volume of a set may be given."""
    path = Path(path)
    name = path.name
    lowered = name.lower()
    stem, dot, last = name.rpartition(".")
    if dot and last.isdigit() and len(last) == 3 and stem.lower().endswith((".7z", ".zip", ".rar")):
        return _numbered(path, lambda number: f"{stem}.{number:03d}", 1)
    if lowered.endswith(".rar"):
        base, dot, part = name[:-4].rpartition(".")
        if dot and part.lower().startswith("part") and part[4:].isdigit():
            width, prefix = len(part) - 4, part[:4]
            return _numbered(path, lambda number: f"{base}.{prefix}{number:0{width}d}{name[-4:]}", 1)
        return _numbered(path, lambda number: f"{name[:-4]}.{name[-3]}{number:02d}", 0, first=path)
    if dot and len(last) == 3 and last[0].lower() == "r" and last[1:].isdigit():
        for extension in (".rar", ".RAR"):
            first = path.with_name(stem + extension)
            if first.is_file():
                return _numbered(first, lambda number: f"{stem}.{last[0]}{number:02d}", 0, first=first)
    return [path]


def _numbered(path, name_of, start, first=None):
    """``first`` (if any) then ``name_of(start)``, ``name_of(start + 1)``...
    as long as they exist; ``[path]`` when the set has no other part."""
    found = [first] if first is not None else []
    number = start
    while True:
        candidate = path.with_name(name_of(number))
        if not candidate.is_file():
            break
        found.append(candidate)
        number += 1
    if len(found) < 2 or path not in found:
        return [path]
    return found


def archive_stem(name):
    """The name of what an archive holds: ``photos.tar.gz`` -> ``photos``,
    ``set.part1.rar`` -> ``set``, ``notes.txt.gz`` -> ``notes.txt``."""
    name = os.path.basename(os.fspath(name))
    lowered = name.lower()
    volume = _volume(lowered)
    if volume is not None:
        name, lowered = name[:len(volume)], volume
    for suffix in _SUFFIXES:
        if lowered.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)]
    stem = name.rpartition(".")[0]
    return stem or f"{name}.contents"


def describe(fmt):
    return FORMATS.get(fmt, fmt or "unknown")


def _is_tar(block):
    if len(block) < 512:
        return False
    if block[257:262] == b"ustar":
        return True
    header = block[:512]
    if not header[0]:
        return False
    try:
        stored = int(header[148:156].replace(b"\0", b" ").strip() or b"x", 8)
    except ValueError:
        return False
    unsigned = sum(header[:148]) + 256 + sum(header[156:])
    signed = sum(byte - 256 if byte > 127 else byte for byte in header[:148] + header[156:]) + 256
    return stored in (unsigned, signed)


def _peek(fmt, head):
    """The first decompressed bytes of a compressed stream, or None."""
    try:
        if fmt == "gz":
            return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(head, 1024)
        if fmt == "bz2":
            return bz2.BZ2Decompressor().decompress(head, 1024)
        if fmt == "xz":
            return lzma.LZMADecompressor(lzma.FORMAT_XZ).decompress(head, 1024)
        if fmt == "lzma":
            return lzma.LZMADecompressor(lzma.FORMAT_ALONE).decompress(head, 1024)
        if fmt == "zst" and _zstd is not None:
            return _zstd.ZstdDecompressor().decompress(head, 1024)
    except Exception:
        return None
    return None


_COMPRESSED = ((b"\x1f\x8b", "gz"), (b"BZh", "bz2"), (b"\xfd7zXZ\x00", "xz"),
               (b"\x28\xb5\x2f\xfd", "zst"), (b"\x1f\x9d", "Z"), (b"\x04\x22\x4d\x18", "lz4"))


_TAR_NAMES = {"gz": (".tar.gz", ".tgz"), "bz2": (".tar.bz2", ".tbz2", ".tbz"), "xz": (".tar.xz", ".txz"),
              "zst": (".tar.zst", ".tzst"), "Z": (".tar.z", ".taz"), "lz4": (".tar.lz4",)}


def _sniff(head, lowered, more=None):
    """``more()`` returns a longer start of the file when the first block
    of a compressed stream does not fit in ``head``."""
    if head.startswith(_ARCHON):
        return "archon"
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"
    if head.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if head.startswith(_SEVENZIP):
        return "7z"
    for magic, fmt in _COMPRESSED:
        if head.startswith(magic):
            inner = _peek(fmt, head)
            if inner == b"" and more is not None:
                inner = _peek(fmt, more())
            if inner:
                return f"tar.{fmt}" if _is_tar(inner) else fmt
            return f"tar.{fmt}" if fmt in ("gz", "bz2", "xz", "zst") and lowered.endswith(_TAR_NAMES[fmt]) \
                else fmt
    if head[:1] == b"\x5d" and lowered.endswith((".lzma", ".tlz")):
        inner = _peek("lzma", head)
        if inner == b"" and more is not None:
            inner = _peek("lzma", more())
        if inner is not None:
            return "tar.lzma" if _is_tar(inner) or (not inner and lowered.endswith((".tar.lzma", ".tlz"))) \
                else "lzma"
    if _is_tar(head):
        return "tar"
    if head.startswith(b"MSCF"):
        return "cab"
    if head[0x8001:0x8006] == b"CD001":
        return "iso"
    if head.startswith(b"xar!"):
        return "xar"
    if head[:6] in (b"070707", b"070701", b"070702") or head[:2] in (b"\xc7\x71", b"\x71\xc7"):
        return "cpio"
    if head.startswith(b"!<arch>\n"):
        return "ar"
    if len(head) > 7 and head[2:4] == b"-l" and head[6:7] == b"-":
        return "lha"
    if head.startswith(b"\x60\xea"):
        return "arj"
    if head.startswith(b"\xed\xab\xee\xdb"):
        return "rpm"
    return None


def detect(path):
    """The format of ``path`` from its first bytes: a key of
    :data:`FORMATS`, ``"archon"`` for ARCHON's own files, or None."""
    with open(path, "rb") as file:
        head = file.read(0x8006)

        def more():
            file.seek(0)
            return file.read(_PEEK)
        return _sniff(head, os.path.basename(os.fspath(path)).lower(), more)


# -- progress and cancellation ----------------------------------------------

class _Abort(BaseException):
    """Carries an exception raised by the caller's progress callback through
    the backends (which may catch ``Exception``), untouched."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


def _guard(progress):
    if progress is None:
        return None

    def report(done):
        try:
            progress(done)
        except BaseException as error:
            raise _Abort(error) from None
    return report


class _Joined(io.RawIOBase):
    """The volumes of a byte-split archive (``x.7z.001``, ``x.7z.002``...)
    read as one seekable file."""

    def __init__(self, parts):
        super().__init__()
        self.files = [open(part, "rb") for part in parts]
        self.starts, total = [], 0
        for file in self.files:
            self.starts.append(total)
            total += os.fstat(file.fileno()).st_size
        self.size, self.position = total, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        base = {0: 0, 1: self.position, 2: self.size}[whence]
        if base + offset < 0:
            raise OSError(errno.EINVAL, "negative seek position")
        self.position = base + offset
        return self.position

    def readinto(self, buffer):
        view = memoryview(buffer).cast("B")
        done = 0
        while done < len(view) and self.position < self.size:
            index = bisect.bisect_right(self.starts, self.position) - 1
            file = self.files[index]
            file.seek(self.position - self.starts[index])
            count = file.readinto(view[done:])
            if not count:
                break
            done += count
            self.position += count
        return done

    def close(self):
        for file in self.files:
            file.close()
        super().close()


def _open_parts(parts):
    return _Joined(parts) if len(parts) > 1 else open(parts[0], "rb")


class _Tracked:
    """A read-only file that reports how many bytes were read from it."""

    def __init__(self, file, progress, size):
        self.file, self.progress, self.size = file, progress, size
        self.count = self.reported = 0

    def _advance(self, count):
        self.count += count
        if self.progress is not None and self.count - self.reported >= _REPORT:
            self.reported = self.count
            self.progress(min(self.count, self.size))

    def read(self, size=-1):
        data = self.file.read(size)
        self._advance(len(data))
        return data

    def readinto(self, buffer):
        count = self.file.readinto(buffer)
        self._advance(count or 0)
        return count

    def seek(self, offset, whence=0):
        return self.file.seek(offset, whence)

    def tell(self):
        return self.file.tell()

    def seekable(self):
        return True

    def readable(self):
        return True

    def writable(self):
        return False

    def flush(self):
        pass

    def close(self):
        pass

    @property
    def closed(self):
        return self.file.closed


# -- built-in readers --------------------------------------------------------

def _zip_time(date_time):
    try:
        return time.mktime(tuple(date_time) + (0, 0, -1))
    except (OverflowError, ValueError):
        return None


def _zip_chunks(archive, info, secret):
    try:
        with archive.open(info, pwd=secret) as member:
            while True:
                chunk = member.read(_CHUNK)
                if not chunk:
                    return
                yield chunk
    except NotImplementedError as error:
        raise UnsupportedArchive(f"zip: {error}") from None
    except RuntimeError as error:
        if "password required" in str(error):
            raise PasswordRequired("this archive is encrypted: a password is needed") from None
        if "Bad password" in str(error):
            raise PasswordRequired("wrong password", wrong=True) from None
        raise
    except zipfile.BadZipFile as error:
        raise ArchiveError(f"damaged zip archive ({error})") from None


def _read_zip(file, password):
    try:
        archive = zipfile.ZipFile(file)
    except zipfile.BadZipFile as error:
        raise ArchiveError(f"damaged zip archive ({error})") from None
    secret = password.encode("utf-8") if password else None
    with archive:
        for info in archive.infolist():
            name = info.filename
            if info.create_system == 0:
                name = name.replace("\\", "/")
            unix = info.external_attr >> 16 if info.create_system == 3 else 0
            mode = (unix & 0o7777) or None
            mtime = _zip_time(info.date_time)
            if stat.S_ISLNK(unix):
                target = b"".join(_zip_chunks(archive, info, secret)).decode("utf-8", "replace")
                yield Entry(name, "symlink", None, mtime, mode, link=target), None
            elif name.endswith("/"):
                yield Entry(name, "dir", None, mtime, mode), None
            else:
                yield (Entry(name, "file", info.file_size, mtime, mode, encrypted=bool(info.flag_bits & 1)),
                       _zip_chunks(archive, info, secret))


def _tar_chunks(archive, member):
    source = archive.extractfile(member)
    while True:
        chunk = source.read(_CHUNK)
        if not chunk:
            return
        yield chunk


def _read_tar(file, fmt):
    try:
        if fmt == "tar.zst":
            if _zstd is None:
                raise UnsupportedArchive("zstd is not available in this Python")
            archive = tarfile.open(fileobj=_zstd.ZstdFile(file), mode="r|")
        elif fmt == "tar.lzma":
            archive = tarfile.open(fileobj=lzma.LZMAFile(file, format=lzma.FORMAT_ALONE), mode="r|")
        else:
            archive = tarfile.open(fileobj=file, mode="r|*")
    except tarfile.CompressionError as error:
        raise UnsupportedArchive(f"tar: {error}") from None
    except (tarfile.ReadError, EOFError) as error:
        raise ArchiveError(f"damaged tar archive ({error})") from None
    with archive:
        try:
            for member in archive:
                mtime = float(member.mtime) if member.mtime else None
                mode = member.mode & 0o7777
                if member.isreg():
                    yield Entry(member.name, "file", member.size, mtime, mode), _tar_chunks(archive, member)
                elif member.isdir():
                    yield Entry(member.name, "dir", None, mtime, mode), None
                elif member.issym():
                    yield Entry(member.name, "symlink", None, mtime, mode, link=member.linkname), None
                elif member.islnk():
                    yield Entry(member.name, "hardlink", None, mtime, mode, link=member.linkname), None
                else:
                    yield Entry(member.name, "special", None, mtime, mode), None
        except (tarfile.ReadError, EOFError) as error:
            raise ArchiveError(f"damaged tar archive ({error})") from None


def _single_chunks(file, fmt):
    if fmt == "gz":
        stream = gzip.GzipFile(fileobj=file, mode="rb")
    elif fmt == "bz2":
        stream = bz2.BZ2File(file)
    elif fmt in ("xz", "lzma"):
        stream = lzma.LZMAFile(file, format=lzma.FORMAT_XZ if fmt == "xz" else lzma.FORMAT_ALONE)
    else:
        if _zstd is None:
            raise UnsupportedArchive("zstd is not available in this Python")
        stream = _zstd.ZstdFile(file)
    errors = (OSError, EOFError, lzma.LZMAError, zlib.error) + ((_zstd.ZstdError,) if _zstd else ())
    with stream:
        while True:
            try:
                chunk = stream.read(_CHUNK)
            except errors as error:
                raise ArchiveError(f"damaged {describe(fmt)} stream ({error})") from None
            if not chunk:
                return
            yield chunk


class _Builtin:
    name = "python"

    def handles(self, fmt):
        if fmt in ("zst", "tar.zst"):
            return _zstd is not None
        return fmt in _BUILTIN

    def read(self, parts, fmt, password, progress):
        path = parts[0]
        with _open_parts(parts) as raw:
            size = raw.seek(0, os.SEEK_END)
            raw.seek(0)
            if fmt == "7z":
                yield from SevenZip(raw, size, progress).read()
                return
            file = _Tracked(raw, progress, size)
            if fmt == "zip":
                yield from _read_zip(file, password)
            elif fmt in _TAR:
                yield from _read_tar(file, fmt)
            else:
                stat_result = os.stat(path)
                yield (Entry(archive_stem(path), "file", None, stat_result.st_mtime, None),
                       _single_chunks(file, fmt))
            if progress is not None:
                progress(size)

    def entries(self, parts, fmt, password):
        if fmt == "7z":
            with _open_parts(parts) as raw:
                return SevenZip(raw, raw.seek(0, os.SEEK_END)).entries()
        return [entry for entry, _ in self.read(parts, fmt, password, None)]


_RAW = {"Z", "lz4"} | _SINGLE


class _Libarchive:
    def __init__(self):
        self.name = f"libarchive {libarchive.version().split()[-1]}"

    def handles(self, fmt):
        return True

    def _raw_entry(self, path):
        return Entry(archive_stem(path), "file", None, os.stat(path).st_mtime, None)

    def read(self, parts, fmt, password, progress):
        produced = False
        try:
            for entry, chunks in libarchive.Reader(parts, password=password, progress=progress).read():
                produced = True
                yield entry, chunks
            return
        except UnsupportedArchive:
            if produced or fmt not in _RAW:
                raise
        for _, chunks in libarchive.Reader(parts, password=password, progress=progress, raw=True).read():
            yield self._raw_entry(parts[0]), chunks

    def entries(self, parts, fmt, password):
        try:
            return libarchive.Reader(parts, password=password).entries()
        except UnsupportedArchive:
            if fmt not in _RAW:
                raise
        libarchive.Reader(parts, password=password, raw=True).entries()
        return [self._raw_entry(parts[0])]


class _External:
    def __init__(self, tool):
        self.tool = tool
        self.name = tool.name


def _backends(fmt, parts=1):
    found = []
    builtin = _Builtin()
    if fmt is not None and builtin.handles(fmt):
        found.append(builtin)
    if libarchive.load() is not None:
        found.append(_Libarchive())
    found.extend(_External(tool) for tool in tools.available(fmt)
                 if parts == 1 or tool.volumes)
    return found


def backends():
    """What this installation can use, best first: ``(name, detail)``."""
    zst = ", zst" if _zstd is not None else ""
    found = [("python", f"zip, tar, gz, bz2, xz, lzma{zst}, 7z (LZMA, LZMA2, Deflate, BZip2)")]
    if libarchive.load() is not None:
        found.append((f"libarchive {libarchive.version().split()[-1]}",
                      "rar, rar5, 7z, zip (AES), cab, iso, xar, cpio, ar, lha, Z, lz4..."))
    found.extend((tool.name, tool.path) for tool in tools.available())
    return found


# -- safe writing ------------------------------------------------------------

_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{n}" for n in range(1, 10)),
             *(f"LPT{n}" for n in range(1, 10))}
_INVALID = str.maketrans({character: "_" for character in '<>:"|?*' + "".join(map(chr, range(32)))})


def _windows_part(part):
    part = part.translate(_INVALID).rstrip(". ") or "_"
    if part.split(".")[0].upper() in _RESERVED:
        part = f"_{part}"
    return part


def _safe_parts(name):
    if "\x00" in name:
        raise UnsafeArchive(f"invalid name in the archive: {name!r}")
    if _WINDOWS:
        name = name.replace("\\", "/")
        if len(name) >= 2 and name[1] == ":" and name[0].isalpha():
            name = name[2:]
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise UnsafeArchive(f"unsafe path in the archive (goes up with ..): {name}")
    if _WINDOWS:
        parts = [_windows_part(part) for part in parts]
    return parts


def _inside(path, root):
    path, root = os.path.normcase(path), os.path.normcase(root)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _drain(chunks):
    for _ in chunks or ():
        pass


class _Writer:
    """Writes entries under ``root``; links are created last and must stay
    inside it."""

    def __init__(self, root, max_bytes=None):
        self.root = os.path.realpath(root)
        self.max_bytes = max_bytes
        self.files = self.bytes = self.skipped = 0
        self.links, self.hardlinks, self.folders = [], [], {}

    def _path(self, name):
        parts = _safe_parts(name)
        return os.path.join(self.root, *parts) if parts else None

    def _through_link(self, path):
        """True when ``path`` lies below a link created under the root (any
        kind: a Windows file link to a folder is not a directory either)."""
        relative = os.path.relpath(path, self.root)
        current = self.root
        for part in relative.split(os.sep):
            if part in ("", os.curdir):
                continue
            current = os.path.join(current, part)
            if os.path.islink(current):
                return True
            if not os.path.lexists(current):
                return False
        return False

    def _folder(self, path):
        try:
            os.makedirs(path, exist_ok=True)
        except (FileExistsError, NotADirectoryError):
            raise ArchiveError("conflicting entries in the archive (a file and a folder share a name)") \
                from None

    def _count(self, size):
        self.bytes += size
        if self.max_bytes is not None and self.bytes > self.max_bytes:
            raise ArchiveError(f"the archive expands beyond the allowed {self.max_bytes} bytes")

    def add(self, entry, chunks):
        path = self._path(entry.name)
        if path is None or entry.kind == "special":
            self.skipped += entry.kind == "special"
            _drain(chunks)
            return
        if entry.kind == "dir":
            self._folder(path)
            self.folders[path] = entry
        elif entry.kind == "symlink":
            self.links.append((path, entry.link or "", entry))
        elif entry.kind == "hardlink":
            self.hardlinks.append((path, entry.link or ""))
        else:
            self._folder(os.path.dirname(path))
            if os.path.isdir(path):
                raise ArchiveError(f"conflicting entries in the archive: {entry.name}")
            with open(path, "wb") as output:
                for chunk in chunks or ():
                    self._count(len(chunk))
                    output.write(chunk)
            self.files += 1
            self._finish(path, entry, 0o600)

    def _finish(self, path, entry, minimum):
        if entry.mode is not None and not _WINDOWS:
            os.chmod(path, (entry.mode & 0o755) | minimum)
        if entry.mtime is not None:
            try:
                os.utime(path, (entry.mtime, entry.mtime))
            except (OverflowError, ValueError, OSError):
                pass

    def finish(self):
        for path, target in self.hardlinks:
            source = os.path.join(self.root, *_safe_parts(target))
            if not os.path.isfile(source) or os.path.islink(source):
                self.skipped += 1
                continue
            self._folder(os.path.dirname(path))
            if os.path.isdir(path):
                raise ArchiveError("conflicting entries in the archive (a link and a folder share a name)")
            self._count(os.path.getsize(source))
            shutil.copy2(source, path)
            self.files += 1
        created = []
        for path, target, entry in self.links:
            parent = os.path.dirname(path)
            if not target or os.path.isabs(target) or target.startswith(("/", "\\")) \
                    or (len(target) > 1 and target[1] == ":"):
                raise UnsafeArchive(f"link to an absolute path in the archive: {entry.name} -> {target}")
            if self._through_link(parent):
                raise UnsafeArchive(f"link inside a linked folder in the archive: {entry.name}")
            self._folder(parent)
            if os.path.realpath(parent) != os.path.normpath(parent):
                raise UnsafeArchive(f"link inside a linked folder in the archive: {entry.name}")
            if not _inside(os.path.realpath(os.path.join(parent, target)), self.root):
                raise UnsafeArchive(f"link pointing outside the archive: {entry.name} -> {target}")
            if os.path.lexists(path):
                if os.path.isdir(path) and not os.path.islink(path):
                    raise ArchiveError(f"conflicting entries in the archive: {entry.name}")
                os.remove(path)
            try:
                # Windows needs to know that a link points to a folder.
                os.symlink(target, path, target_is_directory=os.path.isdir(os.path.join(parent, target)))
            except OSError:
                if not _WINDOWS:
                    raise
                self.skipped += 1
                continue
            created.append((path, entry, target))
        for path, entry, target in created:
            if not _inside(os.path.realpath(path), self.root):
                raise UnsafeArchive(f"link pointing outside the archive: {entry.name} -> {target}")
        for path in sorted(self.folders, key=len, reverse=True):
            if os.path.isdir(path) and not os.path.islink(path):
                self._finish(path, self.folders[path], 0o700)


def _adopt(root, max_bytes=None):
    """Check what an external tool wrote under ``root``."""
    root = os.path.realpath(root)
    files = size = skipped = 0
    for folder, names, filenames in os.walk(root):
        for name in names + filenames:
            path = os.path.join(folder, name)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                if not _inside(os.path.realpath(path), root):
                    raise UnsafeArchive(f"link pointing outside the archive: {os.path.relpath(path, root)}")
            elif stat.S_ISREG(info.st_mode):
                files += 1
                size += info.st_size
                if info.st_mode & 0o7000 and not _WINDOWS:
                    os.chmod(path, info.st_mode & 0o777)
            elif not stat.S_ISDIR(info.st_mode):
                os.remove(path)
                skipped += 1
    if max_bytes is not None and size > max_bytes:
        raise ArchiveError(f"the archive expands beyond the allowed {max_bytes} bytes")
    return files, size, skipped


# -- running the backends ----------------------------------------------------

@dataclass(frozen=True)
class Extraction:
    """What :func:`extract` (``output`` set) or :func:`test` did."""
    output: Path | None
    format: str
    backend: str
    files: int
    bytes: int
    skipped: int = 0


@dataclass(frozen=True)
class Listing:
    format: str
    backend: str
    entries: list


def _install_hint(fmt):
    if _WINDOWS:
        command = "winget install 7zip.7zip"
    elif sys.platform == "darwin":
        command = "brew install sevenzip"
    else:
        command = "sudo apt install 7zip unrar libarchive13t64 (or your distribution's 7zip, unrar, libarchive)"
    return f"install 7-Zip or unrar to open it: {command}"


def _reason(name, error):
    """``name: error`` without repeating the backend's own prefix, as in
    ``libarchive 3.8.5: libarchive: …``."""
    text = str(error)
    prefix = name.split(" ", 1)[0] + ":"
    if text.lower().startswith(prefix.lower()):
        text = text[len(prefix):].lstrip()
    return f"{name}: {text}"


def _failure(fmt, errors, hint=False):
    """``hint``: no external tool was tried although one may succeed."""
    for _, error in errors:
        if not isinstance(error, UnsupportedArchive):
            if hint:
                return type(error)(f"{error}; 7-Zip or unrar may read this volume set, {_install_hint(fmt)}")
            return error
    if fmt is None:
        return UnsupportedArchive("not an archive ARCHON can read (unknown format)")
    reasons = "; ".join(_reason(name, error) for name, error in errors)
    detail = f" ({reasons})" if reasons else ""
    return UnsupportedArchive(f"cannot open this {describe(fmt)} archive here{detail}; {_install_hint(fmt)}")


def _chain(fmt, attempt, parts=1):
    errors = []
    found = _backends(fmt, parts)
    for backend in found:
        try:
            return backend, attempt(backend)
        except (PasswordRequired, UnsafeArchive):
            raise
        except ArchiveError as error:
            errors.append((backend.name, error))
        except OSError as error:
            if error.errno is not None:
                raise
            errors.append((backend.name, ArchiveError(f"{backend.name}: {error}")))
        except Exception as error:
            errors.append((backend.name, ArchiveError(f"{backend.name}: {error}")))
    raise _failure(fmt, errors, parts > 1 and not any(isinstance(backend, _External) for backend in found))


def _source(path, fmt):
    """The volumes to read and the format of the archive ``path``."""
    parts = volumes(path)
    fmt = fmt or detect(parts[0])
    if fmt == "archon":
        raise UnsupportedArchive("this is an ARCHON file: open it with archon decompress")
    return parts, fmt


def _available(path, overwrite):
    if not os.path.lexists(path) or (overwrite and path.is_file() and not path.is_symlink()):
        return path
    name = path.name
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem or path.is_dir():
        stem, extension = name, ""
    elif stem.lower().endswith(".tar"):
        stem, extension = stem[:-4], f"tar.{extension}"
    suffix = f".{extension}" if extension else ""
    number = 1
    while True:
        candidate = path.with_name(f"{stem} ({number}){suffix}")
        if not os.path.lexists(candidate):
            return candidate
        number += 1


def _publish(content, destination, stem, overwrite):
    names = os.listdir(content)
    single = os.path.join(content, names[0]) if len(names) == 1 else None
    if single is not None and not os.path.islink(single):
        target = _available(destination / names[0], overwrite and os.path.isfile(single))
        os.replace(single, target)
    else:
        target = _available(destination / stem, False)
        os.replace(content, target)
    return target


def extract(path, destination=None, *, password=None, overwrite=False, progress=None, max_bytes=None,
            fmt=None):
    """Extract the archive ``path`` into ``destination`` (its folder by
    default) and return an :class:`Extraction`. ``progress(done)`` gets the
    archive bytes read so far, or None while an external tool works; it may
    raise to cancel. ``overwrite`` replaces a file of the same name (never a
    folder). Nothing is left behind on failure."""
    path = Path(path)
    destination = Path(destination) if destination is not None else path.parent
    parts, fmt = _source(path, fmt)
    destination.mkdir(parents=True, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".archon-", dir=destination)
    report = _guard(progress)
    attempts = iter(range(1, 1 << 30))

    def attempt(backend):
        content = os.path.join(staging, f"content-{next(attempts)}")
        os.mkdir(content)
        try:
            if isinstance(backend, _External):
                backend.tool.extract(parts[0], content, password, report)
                files, size, skipped = _adopt(content, max_bytes)
            else:
                writer = _Writer(content, max_bytes)
                for entry, chunks in backend.read(parts, fmt, password, report):
                    writer.add(entry, chunks)
                writer.finish()
                files, size, skipped = writer.files, writer.bytes, writer.skipped
        except BaseException:
            shutil.rmtree(content, ignore_errors=True)
            raise
        return content, files, size, skipped

    try:
        try:
            backend, (content, files, size, skipped) = _chain(fmt, attempt, len(parts))
        except _Abort as abort:
            raise abort.error from None
        output = _publish(content, destination, archive_stem(parts[0]), overwrite)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return Extraction(output, fmt or "unknown", backend.name, files, size, skipped)


def test(path, *, password=None, progress=None, fmt=None):
    """Read every entry of ``path`` (checksums included where the format
    has them) without writing anything."""
    parts, fmt = _source(path, fmt)
    report = _guard(progress)

    def attempt(backend):
        if isinstance(backend, _External):
            backend.tool.test(parts[0], password, report)
            listed = backend.tool.entries(parts[0], password)
            return (sum(entry.kind == "file" for entry in listed),
                    sum(entry.size or 0 for entry in listed if entry.kind == "file"))
        files = size = 0
        for entry, chunks in backend.read(parts, fmt, password, report):
            if entry.kind == "file":
                files += 1
                for chunk in chunks or ():
                    size += len(chunk)
        return files, size

    try:
        backend, (files, size) = _chain(fmt, attempt, len(parts))
    except _Abort as abort:
        raise abort.error from None
    return Extraction(None, fmt or "unknown", backend.name, files, size)


def entries(path, *, password=None, fmt=None):
    """The entries of ``path`` as a :class:`Listing` (nothing is
    decompressed when the format allows it)."""
    parts, fmt = _source(path, fmt)

    def attempt(backend):
        if isinstance(backend, _External):
            return backend.tool.entries(parts[0], password)
        return backend.entries(parts, fmt, password)

    backend, found = _chain(fmt, attempt, len(parts))
    return Listing(fmt or "unknown", backend.name, found)
