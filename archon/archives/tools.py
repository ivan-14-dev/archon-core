"""External extractors, the last resort: 7-Zip, unrar, unar, bsdtar.

They write the files themselves, into a private staging folder that
ARCHON then checks (links, special files, setuid bits) before publishing.
Passwords travel as arguments: they are visible to other local users in
the process list while the tool runs.
"""

import json
import os
import shutil
import subprocess
import sys
import time

from .errors import ArchiveError, PasswordRequired, UnsupportedArchive
from .model import Entry

_POLL = 0.2
_WINDOWS = sys.platform == "win32"


def _windows_paths(*parts):
    for variable in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        root = os.environ.get(variable)
        if root:
            yield os.path.join(root, *parts)


def _find(names, extra=()):
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for path in extra:
        if os.path.isfile(path):
            return path
    return None


def _run(command, progress=None, capture=True):
    """Run ``command``; ``progress(None)`` is called while it runs and may
    raise to stop it (the process is then killed)."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if _WINDOWS else 0
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                               stderr=subprocess.STDOUT, creationflags=flags)
    try:
        if progress is None:
            output, _ = process.communicate()
        else:
            output = b""
            while True:
                try:
                    output, _ = process.communicate(timeout=_POLL)
                    break
                except subprocess.TimeoutExpired:
                    progress(None)
    except BaseException:
        process.kill()
        process.wait()
        raise
    # Windows tools end lines with \r\n: parsers split on "\n" only.
    text = (output or b"").decode("utf-8", "replace")
    return process.returncode, text.replace("\r\n", "\n").replace("\r", "\n")


def _last_lines(text, count=3):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " / ".join(lines[-count:]) or "no output"


class Tool:
    name = ""
    volumes = True  # finds the other volumes of a set from the first one
    formats = None  # None: anything the tool recognises

    def __init__(self, path):
        self.path = path

    def __repr__(self):
        return f"{type(self).__name__}({self.path!r})"

    @classmethod
    def locate(cls):
        return None

    def handles(self, fmt):
        return self.formats is None or fmt in self.formats


class SevenZipTool(Tool):
    name = "7-Zip"

    @classmethod
    def locate(cls):
        return _find(("7zz", "7z", "7za"), _windows_paths("7-Zip", "7z.exe") if _WINDOWS else ())

    def _password(self, password):
        return [f"-p{password}"] if password else []

    def _check(self, code, output, password):
        lowered = output.lower()
        if "wrong password" in lowered or "can not open encrypted archive" in lowered \
                or "cannot open encrypted archive" in lowered or "enter password" in lowered:
            if password:
                raise PasswordRequired("wrong password", wrong=True)
            raise PasswordRequired("this archive is encrypted: a password is needed")
        if code in (0, 1):
            return
        if "can not open the file as archive" in lowered or "cannot open the file as archive" in lowered \
                or "unsupported method" in lowered:
            raise UnsupportedArchive(f"7-Zip: {_last_lines(output)}")
        raise ArchiveError(f"7-Zip failed (code {code}): {_last_lines(output)}")

    def extract(self, archive, folder, password=None, progress=None):
        code, output = _run([self.path, "x", "-y", "-bd", "-sccUTF-8", f"-o{folder}",
                             *self._password(password), "--", os.fspath(archive)], progress)
        self._check(code, output, password)

    def test(self, archive, password=None, progress=None):
        code, output = _run([self.path, "t", "-bd", "-sccUTF-8", *self._password(password),
                             "--", os.fspath(archive)], progress)
        self._check(code, output, password)

    def entries(self, archive, password=None):
        code, output = _run([self.path, "l", "-slt", "-sccUTF-8", *self._password(password),
                             "--", os.fspath(archive)])
        self._check(code, output, password)
        _, _, body = output.partition("\n----------")
        entries = []
        for block in body.split("\n\n"):
            fields = {}
            for line in block.splitlines():
                key, separator, value = line.partition(" = ")
                if separator:
                    fields[key.strip()] = value
            if "Path" not in fields:
                continue
            attributes = fields.get("Attributes", "")
            directory = fields.get("Folder") == "+" or attributes.startswith("D")
            size = fields.get("Size", "")
            entries.append(Entry(fields["Path"].replace("\\", "/") if _WINDOWS else fields["Path"],
                                 "dir" if directory else "file",
                                 None if directory or not size.isdigit() else int(size),
                                 _parse_time(fields.get("Modified")),
                                 encrypted=fields.get("Encrypted") == "+"))
        return entries


class UnrarTool(Tool):
    name = "unrar"
    formats = {"rar"}

    @classmethod
    def locate(cls):
        return _find(("unrar", "UnRAR"), _windows_paths("WinRAR", "UnRAR.exe") if _WINDOWS else ())

    def _password(self, password):
        return [f"-p{password}" if password else "-p-"]

    def _check(self, code, output, password):
        lowered = output.lower()
        if code == 11 or "incorrect password" in lowered or "wrong password" in lowered:
            if not password:
                raise PasswordRequired("this archive is encrypted: a password is needed")
            raise PasswordRequired("wrong password", wrong=True)
        if "encrypted" in lowered and ("password" in lowered or not password) and code not in (0,):
            raise PasswordRequired("this archive is encrypted: a password is needed")
        if code in (0, 1):
            return
        if "is not rar archive" in lowered or "not a rar archive" in lowered:
            raise UnsupportedArchive(f"unrar: {_last_lines(output)}")
        raise ArchiveError(f"unrar failed (code {code}): {_last_lines(output)}")

    def extract(self, archive, folder, password=None, progress=None):
        target = os.path.join(os.fspath(folder), "")
        code, output = _run([self.path, "x", "-y", "-o+", "-idcdp", *self._password(password),
                             "--", os.fspath(archive), target], progress)
        self._check(code, output, password)

    def test(self, archive, password=None, progress=None):
        code, output = _run([self.path, "t", "-idcdp", *self._password(password), "--",
                             os.fspath(archive)], progress)
        self._check(code, output, password)

    def entries(self, archive, password=None):
        code, output = _run([self.path, "vt", *self._password(password), "--", os.fspath(archive)])
        self._check(code, output, password)
        entries, fields = [], {}

        def flush():
            if "Name" in fields:
                kind = fields.get("Type", "File").lower()
                directory = kind.startswith("dir")
                size = fields.get("Size", "")
                entries.append(Entry(fields["Name"].replace("\\", "/") if _WINDOWS else fields["Name"],
                                     "dir" if directory else ("symlink" if "link" in kind else "file"),
                                     None if directory or not size.isdigit() else int(size),
                                     _parse_time(fields.get("mtime", "")[:19]),
                                     encrypted="encrypted" in fields.get("Flags", "").lower()))
            fields.clear()

        for line in output.splitlines():
            key, separator, value = line.strip().partition(": ")
            if not separator:
                continue
            if key == "Name":
                flush()
            fields[key] = value
        flush()
        return entries


class UnarTool(Tool):
    name = "unar"

    @classmethod
    def locate(cls):
        found = _find(("unar",))
        return found if found and shutil.which("lsar") else None

    @property
    def lsar(self):
        return os.path.join(os.path.dirname(self.path), "lsar" + (".exe" if _WINDOWS else ""))

    def _password(self, password):
        return ["-p", password] if password else []

    def _check(self, code, output, password):
        lowered = output.lower()
        if "password" in lowered and code:
            if password:
                raise PasswordRequired("wrong password", wrong=True)
            raise PasswordRequired("this archive is encrypted: a password is needed")
        if code:
            if "couldn't recognize" in lowered or "not supported" in lowered:
                raise UnsupportedArchive(f"unar: {_last_lines(output)}")
            raise ArchiveError(f"unar failed (code {code}): {_last_lines(output)}")

    def extract(self, archive, folder, password=None, progress=None):
        code, output = _run([self.path, "-q", "-o", os.fspath(folder), "-D", "-f", "-k", "skip",
                             *self._password(password), "--", os.fspath(archive)], progress)
        self._check(code, output, password)

    def test(self, archive, password=None, progress=None):
        code, output = _run([self.lsar, "-t", *self._password(password), "--", os.fspath(archive)],
                            progress)
        self._check(code, output, password)

    def entries(self, archive, password=None):
        code, output = _run([self.lsar, "-j", *self._password(password), "--", os.fspath(archive)])
        self._check(code, output, password)
        try:
            listing = json.loads(output)
        except ValueError as error:
            raise ArchiveError(f"lsar: unreadable listing ({error})") from None
        entries = []
        for item in listing.get("lsarContents", []):
            directory = bool(item.get("XADIsDirectory"))
            link = item.get("XADLinkDestination")
            entries.append(Entry(item.get("XADFileName", ""),
                                 "dir" if directory else ("symlink" if link else "file"),
                                 None if directory else item.get("XADFileSize"),
                                 _parse_time(str(item.get("XADLastModificationDate", ""))[:19]),
                                 link=link, encrypted=bool(item.get("XADIsEncrypted"))))
        return entries


class BsdtarTool(Tool):
    name = "bsdtar"
    volumes = False

    @classmethod
    def locate(cls):
        if _WINDOWS:
            root = os.environ.get("SystemRoot", r"C:\Windows")
            return _find(("bsdtar",), (os.path.join(root, "System32", "tar.exe"),))
        if sys.platform == "darwin":
            return _find(("bsdtar",), ("/usr/bin/tar",))
        return _find(("bsdtar",))

    def _password(self, password):
        return ["--passphrase", password] if password else []

    def _check(self, code, output, password):
        if not code:
            return
        lowered = output.lower()
        if "passphrase" in lowered or "password" in lowered:
            if password and "incorrect" in lowered:
                raise PasswordRequired("wrong password", wrong=True)
            raise PasswordRequired("this archive is encrypted: a password is needed")
        if "unrecognized archive format" in lowered or "unsupported" in lowered or "encrypt" in lowered:
            raise UnsupportedArchive(f"bsdtar: {self._message(output)}")
        raise ArchiveError(f"bsdtar failed (code {code}): {self._message(output)}")

    @staticmethod
    def _message(output):
        """bsdtar's own lines without its ``bsdtar:``/``tar:`` prefix and the
        closing "Error exit delayed from previous errors"."""
        lines = []
        for line in output.splitlines():
            line = line.strip()
            for prefix in ("bsdtar.exe:", "bsdtar:", "tar.exe:", "tar:"):
                if line.lower().startswith(prefix):
                    line = line[len(prefix):].strip()
                    break
            if line and not line.lower().startswith("error exit delayed"):
                lines.append(line)
        return _last_lines("\n".join(lines))

    def extract(self, archive, folder, password=None, progress=None):
        code, output = _run([self.path, "-x", "--no-same-owner", *self._password(password), "-f",
                             os.fspath(archive), "-C", os.fspath(folder)], progress)
        self._check(code, output, password)

    def test(self, archive, password=None, progress=None):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if _WINDOWS else 0
        process = subprocess.Popen([self.path, "-x", "-O", *self._password(password), "-f",
                                    os.fspath(archive)], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   creationflags=flags)
        try:
            while True:
                try:
                    _, errors = process.communicate(timeout=_POLL)
                    break
                except subprocess.TimeoutExpired:
                    if progress is not None:
                        progress(None)
        except BaseException:
            process.kill()
            process.wait()
            raise
        self._check(process.returncode, errors.decode("utf-8", "replace"), password)

    def entries(self, archive, password=None):
        code, output = _run([self.path, "-t", *self._password(password), "-f", os.fspath(archive)])
        self._check(code, output, password)
        return [Entry(line.rstrip("/"), "dir" if line.endswith("/") else "file")
                for line in output.splitlines() if line]


TOOLS = (SevenZipTool, UnrarTool, UnarTool, BsdtarTool)


def _parse_time(text):
    if not text:
        return None
    try:
        return time.mktime(time.strptime(text.strip()[:19], "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def available(fmt=None):
    """Installed tools, best first (``fmt`` keeps those that read it)."""
    found = []
    for tool in TOOLS:
        path = tool.locate()
        if path:
            instance = tool(path)
            if fmt is None or instance.handles(fmt):
                found.append(instance)
    if fmt == "rar":
        found.sort(key=lambda tool: not isinstance(tool, UnrarTool))
    return found
