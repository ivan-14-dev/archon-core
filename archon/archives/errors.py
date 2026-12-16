"""Errors raised while reading foreign archives (zip, rar, 7z, tar...)."""


class ArchiveError(ValueError):
    """The archive cannot be read: damaged, truncated or not an archive."""


class UnsupportedArchive(ArchiveError):
    """No available reader handles this archive (or one of its features)."""


class PasswordRequired(ArchiveError):
    """The archive is encrypted: no password was given (``wrong`` is False)
    or the given password is wrong (``wrong`` is True)."""

    def __init__(self, message, *, wrong=False):
        super().__init__(message)
        self.wrong = wrong


class UnsafeArchive(ArchiveError):
    """An entry would land outside the destination folder."""
