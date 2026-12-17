"""libarchive through ctypes, when the system has it.

macOS ships it (/usr/lib/libarchive.2.dylib), Windows 10 and 11 as
archiveint.dll (behind tar.exe and the Explorer), most Linux desktops as
libarchive.so.13 (Debian and Ubuntu: libarchive13). It reads rar and rar5,
7z with every method, zip with encryption, cab, iso, lha, xar, cpio, ar...
ARCHON_LIBARCHIVE (a library file) takes precedence. Nothing is written by
libarchive: entries and data are handed to ARCHON's safe writer.
"""

import ctypes
import ctypes.util
import os
import sys
import threading

from . import rar
from .errors import ArchiveError, PasswordRequired, UnsupportedArchive
from .model import Entry

_OK, _EOF, _RETRY, _WARN = 0, 1, -10, -20
_IFMT, _IFREG, _IFDIR, _IFLNK = 0o170000, 0o100000, 0o040000, 0o120000
_CHUNK = 1 << 20
_lock = threading.Lock()
# Every format but mtree (which reads the files it names from the local
# disk) and raw (only asked for single compressed streams).
_FORMATS = ("7zip", "ar", "cab", "cpio", "empty", "iso9660", "lha", "rar", "rar5", "tar", "warc", "xar",
            "zip")
_library = None
_loaded = False


def _candidates():
    configured = os.environ.get("ARCHON_LIBARCHIVE")
    if configured:
        yield configured
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        for name in ("libarchive.so.13", "libarchive.13.dylib", "archive.dll"):
            yield os.path.join(bundled, name)
    if sys.platform == "win32":
        yield from ("archive.dll", "libarchive.dll", "archiveint.dll")
    elif sys.platform == "darwin":
        yield from ("/usr/lib/libarchive.2.dylib", "/opt/homebrew/opt/libarchive/lib/libarchive.13.dylib",
                    "/usr/local/opt/libarchive/lib/libarchive.13.dylib")
    else:
        yield "libarchive.so.13"
    found = ctypes.util.find_library("archive")
    if found:
        yield found


def _bind(library):
    p, c_int, c_char_p, c_int64 = ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int64
    time_t = ctypes.c_int64 if sys.platform == "win32" else ctypes.c_long
    signatures = {
        "archive_version_string": (c_char_p, []),
        "archive_read_new": (p, []),
        "archive_read_support_filter_all": (c_int, [p]),
        "archive_read_support_format_all": (c_int, [p]),
        "archive_read_support_format_raw": (c_int, [p]),
        "archive_read_add_passphrase": (c_int, [p, c_char_p]),
        "archive_read_next_header": (c_int, [p, ctypes.POINTER(p)]),
        "archive_read_data": (ctypes.c_ssize_t, [p, p, ctypes.c_size_t]),
        "archive_read_data_skip": (c_int, [p]),
        "archive_read_free": (c_int, [p]),
        "archive_error_string": (c_char_p, [p]),
        "archive_format_name": (c_char_p, [p]),
        "archive_filter_bytes": (c_int64, [p, c_int]),
        "archive_entry_filetype": (ctypes.c_uint, [p]),
        "archive_entry_perm": (ctypes.c_uint, [p]),
        "archive_entry_size": (c_int64, [p]),
        "archive_entry_size_is_set": (c_int, [p]),
        "archive_entry_mtime": (time_t, [p]),
        "archive_entry_mtime_is_set": (c_int, [p]),
    }
    if sys.platform == "win32":
        signatures["archive_read_open_filename_w"] = (c_int, [p, ctypes.c_wchar_p, ctypes.c_size_t])
    else:
        signatures["archive_read_open_filename"] = (c_int, [p, c_char_p, ctypes.c_size_t])
        signatures["archive_read_open_filenames"] = (c_int, [p, ctypes.POINTER(c_char_p), ctypes.c_size_t])
    for name, (restype, argtypes) in signatures.items():
        function = getattr(library, name)
        function.restype, function.argtypes = restype, argtypes
    optional = {"archive_entry_is_encrypted": (c_int, [p]),
                "archive_read_open_filenames_w": (c_int, [p, ctypes.POINTER(ctypes.c_wchar_p), ctypes.c_size_t])}
    for name in _FORMATS:
        optional[f"archive_read_support_format_{name}"] = (c_int, [p])
    for field in ("pathname", "symlink", "hardlink"):
        optional[f"archive_entry_{field}_utf8"] = (c_char_p, [p])
        optional[f"archive_entry_{field}_w"] = (ctypes.c_wchar_p, [p])
        optional[f"archive_entry_{field}"] = (c_char_p, [p])
    for name, (restype, argtypes) in optional.items():
        function = getattr(library, name, None)
        if function is not None:
            function.restype, function.argtypes = restype, argtypes
    return library


def load():
    """The bound library, or None when the system has none."""
    global _library, _loaded
    with _lock:
        if not _loaded:
            _loaded = True
            for candidate in _candidates():
                try:
                    _library = _bind(ctypes.CDLL(candidate))
                    break
                except (OSError, AttributeError):
                    continue
        return _library


def version():
    library = load()
    return library.archive_version_string().decode("ascii", "replace") if library else None


def _text(library, entry, field):
    for suffix, decode in (("_utf8", lambda value: value.decode("utf-8", "replace")),
                           ("_w", lambda value: value),
                           ("", os.fsdecode)):
        function = getattr(library, f"archive_entry_{field}{suffix}", None)
        if function is None:
            continue
        value = function(entry)
        if value:
            return decode(value)
    return None


def _error(library, handle, password):
    message = (library.archive_error_string(handle) or b"").decode("utf-8", "replace") or "read error"
    lowered = message.lower()
    if "passphrase" in lowered or "password" in lowered:
        if "incorrect" in lowered or "wrong" in lowered or (password and "required" not in lowered):
            return PasswordRequired(f"wrong password ({message})", wrong=True)
        return PasswordRequired(f"this archive is encrypted: a password is needed ({message})")
    if "encrypt" in lowered or "unsupported" in lowered or "not supported" in lowered:
        return UnsupportedArchive(f"libarchive: {message}")
    if "unrecognized archive format" in lowered:
        return UnsupportedArchive(f"libarchive: {message}")
    return ArchiveError(f"damaged archive ({message})")


class Reader:
    """Entries of ``path`` read by libarchive; ``raw`` reads a single
    compressed stream (``.Z``, ``.lz4``...) as one entry. ``path`` may be
    the list of the volumes of a set, first one first."""

    def __init__(self, path, *, password=None, raw=False, progress=None):
        self.library = load()
        if self.library is None:
            raise UnsupportedArchive("libarchive is not available")
        self.paths = [os.fspath(item) for item in path] if isinstance(path, (list, tuple)) \
            else [os.fspath(path)]
        self.password, self.raw, self.progress = password, raw, progress
        self.format = None

    def _open_files(self, handle):
        library, paths = self.library, self.paths
        if len(paths) == 1:
            if sys.platform == "win32":
                return library.archive_read_open_filename_w(handle, paths[0], 1 << 16)
            return library.archive_read_open_filename(handle, os.fsencode(paths[0]), 1 << 16)
        if sys.platform == "win32":
            function = getattr(library, "archive_read_open_filenames_w", None)
            if function is None:
                library.archive_read_free(handle)
                raise UnsupportedArchive("this libarchive cannot read multi-volume archives")
            self._names = (ctypes.c_wchar_p * (len(paths) + 1))(*paths, None)
        else:
            function = library.archive_read_open_filenames
            self._names = (ctypes.c_char_p * (len(paths) + 1))(*map(os.fsencode, paths), None)
        return function(handle, self._names, 1 << 16)

    def _open(self):
        library = self.library
        handle = library.archive_read_new()
        if not handle:
            raise MemoryError("libarchive: cannot allocate a reader")
        library.archive_read_support_filter_all(handle)
        if self.raw:
            library.archive_read_support_format_raw(handle)
        else:
            enabled = [getattr(library, f"archive_read_support_format_{name}", None) for name in _FORMATS]
            if any(enabled):
                for function in filter(None, enabled):
                    function(handle)
            else:
                library.archive_read_support_format_all(handle)
        if self.password:
            library.archive_read_add_passphrase(handle, self.password.encode("utf-8"))
        status = self._open_files(handle)
        if status < _WARN:
            error = _error(library, handle, self.password)
            library.archive_read_free(handle)
            raise error
        return handle

    def _entry(self, handle, entry):
        library = self.library
        filetype = library.archive_entry_filetype(entry) & _IFMT
        name = _text(library, entry, "pathname") or ""
        hardlink = _text(library, entry, "hardlink")
        size = library.archive_entry_size(entry) if library.archive_entry_size_is_set(entry) else None
        mtime = float(library.archive_entry_mtime(entry)) if library.archive_entry_mtime_is_set(entry) else None
        encrypted = bool(getattr(library, "archive_entry_is_encrypted", lambda entry: 0)(entry) > 0)
        mode = library.archive_entry_perm(entry) & 0o7777
        if hardlink:
            return Entry(name, "hardlink", None, mtime, mode, link=hardlink, encrypted=encrypted)
        if filetype == _IFLNK:
            return Entry(name, "symlink", None, mtime, mode, link=_text(library, entry, "symlink") or "")
        if filetype == _IFDIR:
            return Entry(name, "dir", None, mtime, mode)
        if filetype in (_IFREG, 0):
            return Entry(name, "file", size, mtime, mode, encrypted=encrypted)
        return Entry(name, "special", None, mtime, mode)

    def _headers(self, handle):
        library = self.library
        entry = ctypes.c_void_p()
        while True:
            status = library.archive_read_next_header(handle, ctypes.byref(entry))
            if self.format is None:
                self.format = (library.archive_format_name(handle) or b"").decode("ascii", "replace")
                if self.format.lower().startswith("mtree"):
                    raise UnsupportedArchive("not an archive")
            if status == _EOF:
                return
            if status == _RETRY:
                continue
            if status < _WARN:
                raise _error(library, handle, self.password)
            yield self._entry(handle, entry)

    def entries(self):
        handle = self._open()
        try:
            return list(self._headers(handle))
        finally:
            self.library.archive_read_free(handle)

    def _data_error(self, handle):
        error = _error(self.library, handle, self.password)
        # libarchive 3.7 reads the encrypted files of a RAR5 archive as if they
        # were not, then fails on a checksum: report it as encrypted, not damaged.
        if type(error) is ArchiveError and self.paths and rar.encrypted(self.paths[0]):
            return UnsupportedArchive("libarchive: this RAR archive is encrypted, "
                                      "which libarchive cannot decrypt")
        return error

    def _data(self, handle, entry):
        """The data of ``entry``; a short read is an error, never a smaller
        file (libarchive ends a member cut at the end of a volume quietly)."""
        library = self.library
        buffer = ctypes.create_string_buffer(_CHUNK)
        total = 0
        while True:
            count = library.archive_read_data(handle, buffer, _CHUNK)
            if count == 0:
                break
            if count < 0:
                if count == _RETRY:
                    continue
                if count == _WARN:
                    break
                raise self._data_error(handle)
            total += count
            if self.progress is not None:
                self.progress(max(0, library.archive_filter_bytes(handle, -1)))
            yield buffer.raw[:count]
        if entry.size is not None and total != entry.size:
            raise ArchiveError(f"incomplete data for {entry.name}: {total:,} of {entry.size:,} bytes "
                               "(damaged archive, or a missing volume)")

    def read(self):
        """Yield ``(entry, chunks)``; ``chunks`` must be consumed (or
        dropped) before the next entry is requested."""
        handle = self._open()
        try:
            for entry in self._headers(handle):
                if entry.kind == "file":
                    yield entry, self._data(handle, entry)
                else:
                    yield entry, None
                if self.progress is not None:
                    self.progress(max(0, self.library.archive_filter_bytes(handle, -1)))
        finally:
            self.library.archive_read_free(handle)
