"""Atomic replacement for archive and restored file destinations."""

import os
import secrets
import stat
from contextlib import contextmanager


def _create_staging(directory, prefix):
    """Create an exclusive sibling file whose mode follows the process umask.

    ``tempfile.mkstemp`` always uses 0600, which made every published archive
    and restored file private regardless of the caller's umask.
    """
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    for _ in range(100):
        name = os.path.join(directory, prefix + secrets.token_hex(8))
        try:
            return os.open(name, flags, 0o666), name
        except FileExistsError:
            continue
    raise FileExistsError("Could not create a unique staging file")


def _existing_mode(destination):
    try:
        return stat.S_IMODE(os.stat(destination).st_mode) & 0o777
    except (FileNotFoundError, NotADirectoryError):
        return None


@contextmanager
def atomic_binary_writer(path, before_replace=None, prefix=".archon-"):
    """Publish only after writing, syncing and optional final validation succeed.

    ``before_replace`` runs after the staging file is flushed, synced and closed,
    immediately before replacement. A callback failure preserves the destination.
    New files receive 0666 filtered by the umask; replacing an existing file
    keeps its permission bits, so a private destination never becomes readable.
    """
    destination = os.path.abspath(os.fspath(path))
    descriptor, temporary = _create_staging(os.path.dirname(destination), prefix)
    try:
        mode = _existing_mode(destination)
        if mode is not None and hasattr(os, "fchmod"):
            os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = None
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(temporary, destination)
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if os.path.exists(temporary):
            os.unlink(temporary)
