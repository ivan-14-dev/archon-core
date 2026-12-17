"""Is a RAR archive encrypted? (headers only, no decryption)

Some libarchive releases (3.7.x) do not flag the encrypted files of a RAR5
archive and then fail on a checksum, so ARCHON would call an encrypted archive
"damaged". This reads the block headers to tell the two cases apart.
"""

RAR4_SIGNATURE = b"Rar!\x1a\x07\x00"
RAR5_SIGNATURE = b"Rar!\x1a\x07\x01\x00"

_MAX_HEADERS = 100_000          # bounded work on hostile input
_RAR4_FILE, _RAR4_MAIN = 0x74, 0x73
_RAR4_PASSWORD, _RAR4_ENCRYPTED_HEADERS, _RAR4_LONG_BLOCK = 0x0004, 0x0080, 0x8000
_RAR5_FILE, _RAR5_SERVICE, _RAR5_ENCRYPTION, _RAR5_END = 2, 3, 4, 5
_RAR5_EXTRA, _RAR5_DATA, _RAR5_CRYPT_RECORD = 0x0001, 0x0002, 0x01


def _vint(data, position):
    """RAR5 variable-length integer: 7 bits per byte, low bits first."""
    value = shift = 0
    for index in range(position, min(position + 10, len(data))):
        byte = data[index]
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index + 1
        shift += 7
    raise ValueError("truncated or invalid RAR5 integer")


def _rar5_header(file, offset):
    """(header kind, extra area, offset of the next header), or None at the end."""
    file.seek(offset)
    head = file.read(4 + 3)          # CRC32, then the header size (a short integer)
    if len(head) < 5:
        return None
    size, start = _vint(head, 4)
    if size == 0 or size > 2 * 1024 * 1024:
        return None
    file.seek(offset + start)
    header = file.read(size)
    if len(header) < size:
        return None
    kind, position = _vint(header, 0)
    flags, position = _vint(header, position)
    extra = data = 0
    if flags & _RAR5_EXTRA:
        extra, position = _vint(header, position)
    if flags & _RAR5_DATA:
        data, _ = _vint(header, position)
    area = header[size - extra:] if 0 < extra <= size else b""
    return kind, area, offset + start + size + data


def _rar5_crypt_record(area):
    """True if a file or service header's extra area holds an encryption record."""
    cursor = 0
    while cursor < len(area):
        record, cursor = _vint(area, cursor)
        end = cursor + record
        if record == 0 or end > len(area):
            return False
        if _vint(area, cursor)[0] == _RAR5_CRYPT_RECORD:
            return True
        cursor = end
    return False


def _rar5(file, offset):
    for _ in range(_MAX_HEADERS):
        header = _rar5_header(file, offset)
        if header is None:
            return False
        kind, area, offset = header
        if kind == _RAR5_ENCRYPTION:
            return True                  # headers themselves are encrypted
        if kind == _RAR5_END:
            return False
        if kind in (_RAR5_FILE, _RAR5_SERVICE) and _rar5_crypt_record(area):
            return True
    return False


def _rar4(file, offset):
    for _ in range(_MAX_HEADERS):
        file.seek(offset)
        head = file.read(11)
        if len(head) < 7:
            return False
        kind, flags = head[2], int.from_bytes(head[3:5], "little")
        size = int.from_bytes(head[5:7], "little")
        if size < 7:
            return False
        if kind == _RAR4_MAIN and flags & _RAR4_ENCRYPTED_HEADERS:
            return True
        if kind == _RAR4_FILE and flags & _RAR4_PASSWORD:
            return True
        added = int.from_bytes(head[7:11], "little") if flags & _RAR4_LONG_BLOCK and len(head) == 11 else 0
        offset += size + added
    return False


def encrypted(path):
    """True if the RAR archive (first volume) ``path`` has encrypted files or
    headers; False if not, if it is not a RAR archive, or if it cannot tell."""
    try:
        with open(path, "rb") as file:
            # Self-extracting archives put the signature after the program.
            start = file.read(1 << 20)
            position = start.find(b"Rar!\x1a\x07")
            if position < 0:
                return False
            if start.startswith(RAR5_SIGNATURE, position):
                return _rar5(file, position + len(RAR5_SIGNATURE))
            if start.startswith(RAR4_SIGNATURE, position):
                return _rar4(file, position + len(RAR4_SIGNATURE))
    except (OSError, ValueError):
        pass
    return False
