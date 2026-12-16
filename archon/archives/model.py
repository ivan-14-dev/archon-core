"""What a reader reports for each archive entry."""

from dataclasses import dataclass

KINDS = ("file", "dir", "symlink", "hardlink", "special")


@dataclass(frozen=True)
class Entry:
    """One archive member. ``name`` is a relative path with ``/``
    separators, as stored (the writer sanitizes it); ``link`` is the target
    of a symbolic or hard link; ``mode`` holds permission bits when known."""

    name: str
    kind: str = "file"
    size: int | None = None
    mtime: float | None = None
    mode: int | None = None
    link: str | None = None
    encrypted: bool = False

    def as_dict(self):
        return {"name": self.name, "kind": self.kind, "size": self.size, "mtime": self.mtime,
                "mode": None if self.mode is None else oct(self.mode), "link": self.link,
                "encrypted": self.encrypted}
