#!/usr/bin/env python3
"""Generate lzma block test vectors for archon/tests/js/lzma_test.mjs.

Usage: python3 make_lzma_vectors.py [--quick] OUTDIR

--quick skips the large blocks and most levels (for the regular unit test run).

Needs a Python with the lzma module and the ARCHON sources. Payloads are ARCHON lzma block
payloads (filter byte, then raw LZMA2). Writes OUTDIR/manifest.json:

  {"valid":   [{"file", "plain", "size", "filter", "distance", "source"}],
   "invalid": [{"file", "size", "reason"}],
   "corrupt": [{"file", "size", "source", "python_sha256"}],
   "bench":   [{"file", "plain", "size", "source"}]}

Paths are relative to OUTDIR. Every vector's expectation comes from ARCHON's Python reader
(archon/core/entropy_coder.py, backed by liblzma): "invalid" payloads are rejected by it,
"corrupt" payloads are mutated or spliced streams whose python_sha256 is the SHA-256 of the output
Python accepts, or null if it rejects them. The JavaScript decoder must agree exactly.
"""

import hashlib
import json
import lzma
import math
import random
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from archon.core.entropy_coder import EntropyCoder, _lzma_raw  # noqa: E402

_CODER = EntropyCoder()

KIB = 1024
MIB = 1024 * KIB
EXTREME = lzma.PRESET_EXTREME
SIZES = (0, 1, 2, 5, 100, 5000, 70 * KIB, 300 * KIB)
HEADERS = (b"\x00", b"\x01", b"\x02\x00", b"\x02\x03", b"\x02\xff")
OPTIONS = (None, {"lc": 4, "lp": 0, "pb": 0}, {"lc": 0, "lp": 2, "pb": 2}, {"lc": 1, "lp": 3, "pb": 4},
           {"lc": 0, "lp": 0, "pb": 0}, {"lc": 2, "lp": 2, "pb": 1, "mode": lzma.MODE_FAST})

WORDS = (
    "the of and to in is was that for on with as by at from this be are or an it which archon block "
    "frame codec stream window offset literal sequence range coder dictionary match distance filter "
    "player buffer chunk index manifest compress lossless entropy checksum header payload video audio"
).split()


def text(rng, n):
    out, size = [], 0
    while size < n:
        line = " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 18)))
        line = line.capitalize() + rng.choice((".", ".", "!", "?", ",")) + rng.choice(("\n", " ", " "))
        out.append(line)
        size += len(line)
    return "".join(out).encode()[:n]


def wave(rng, n):
    """16-bit stereo audio: what the delta filter (distance 4) is for."""
    phase, out = rng.random() * 6, bytearray()
    for i in range(n // 4 + 1):
        left = int(9000 * math.sin(phase + i / 37)) + rng.randint(-40, 40)
        right = int(7000 * math.cos(phase + i / 53)) + rng.randint(-40, 40)
        out += struct.pack("<hh", left, right)
    return bytes(out[:n])


def gradient(rng, n):
    """RGB pixels (delta distance 3)."""
    width = 640
    return bytes((x * 3 + y + c * 50 + rng.randint(0, 2)) & 0xFF
                 for i in range(n // 3 + 1) for x, y in [(i % width, i // width)] for c in range(3))[:n]


def x86(rng, n):
    """Machine code: the Python executable, then calls and jumps with nearby targets."""
    code = Path(sys.executable).resolve().read_bytes()
    start = rng.randrange(max(1, len(code) - n)) if len(code) > n else 0
    out = bytearray(code[start:start + n])
    while len(out) < n:
        if rng.random() < 0.3:
            out += bytes((rng.choice((0xE8, 0xE9)),)) + struct.pack("<i", rng.randint(-5000, 5000))
        elif rng.random() < 0.1:
            out += bytes(rng.choice((0xE8, 0xE9, 0x00, 0xFF)) for _ in range(rng.randint(1, 9)))
        else:
            out += rng.randbytes(rng.randint(1, 12))
    return bytes(out[:n])


def mixed(rng, n):
    out = bytearray()
    while len(out) < n:
        kind = rng.choice((text, wave, x86, lambda r, k: r.randbytes(k), lambda r, k: bytes(k)))
        out += kind(rng, rng.randint(1, 40 * KIB))
    return bytes(out[:n])


KINDS = {
    "text": text, "random": lambda rng, n: rng.randbytes(n), "zeros": lambda rng, n: bytes(n),
    "x86": x86, "wave": wave, "gradient": gradient, "mixed": mixed,
}


def reference(payload, size):
    """Output of ARCHON's Python reader, or None when it rejects the payload."""
    try:
        return _CODER.decode(payload, size, {"coder": "lzma"})
    except ValueError:
        return None


def chunks(stream):
    """Yield (offset, control) of each LZMA2 chunk of a well-formed raw stream."""
    pos = 0
    while stream[pos]:
        control = stream[pos]
        yield pos, control
        if control >= 0x80:
            pos += 6 + (control >= 0xC0) + struct.unpack_from(">H", stream, pos + 3)[0]
        else:
            pos += 4 + struct.unpack_from(">H", stream, pos + 1)[0]


class Writer:
    def __init__(self, root):
        self.root = root
        self.manifest = {"valid": [], "invalid": [], "corrupt": [], "bench": []}
        self.plains = {}
        self.sources = []

    def plain(self, data):
        key = hashlib.sha256(data).hexdigest()
        if key not in self.plains:
            self.plains[key] = f"plain_{len(self.plains)}.bin"
            (self.root / self.plains[key]).write_bytes(data)
        return self.plains[key]

    def valid(self, source, data, payload, corruptible=True):
        assert reference(payload, len(data)) == data, source
        file = f"valid_{len(self.manifest['valid'])}.lzma"
        (self.root / file).write_bytes(payload)
        kind = payload[0]
        self.manifest["valid"].append({
            "file": file, "plain": self.plain(data), "size": len(data), "source": source,
            "filter": ("none", "x86", "delta")[kind], "distance": payload[1] + 1 if kind == 2 else 0,
        })
        if corruptible and len(payload) <= 160 * KIB:
            self.sources.append((source, payload, len(data)))

    def invalid(self, reason, payload, size):
        assert reference(payload, size) is None, reason
        file = f"invalid_{len(self.manifest['invalid'])}.lzma"
        (self.root / file).write_bytes(payload)
        self.manifest["invalid"].append({"file": file, "size": size, "reason": reason})

    def differential(self, source, payload, size):
        out = reference(payload, size)
        file = f"corrupt_{len(self.manifest['corrupt'])}.lzma"
        (self.root / file).write_bytes(payload)
        self.manifest["corrupt"].append({
            "file": file, "size": size, "source": source,
            "python_sha256": None if out is None else hashlib.sha256(out).hexdigest(),
        })
        return out is not None


def main():
    args = sys.argv[1:]
    quick = "--quick" in args
    args = [a for a in args if a != "--quick"]
    if len(args) != 1:
        sys.exit(__doc__)
    root = Path(args[0])
    root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(20250303)
    w = Writer(root)
    levels = (1, 6, 9 | EXTREME) if quick else (0, 1, 3, 6, 9, 9 | EXTREME)

    # What ARCHON writes: EntropyCoder picks the filter and literal options from 64 KiB up.
    for kind, make in KINDS.items():
        for size in SIZES:
            data = make(rng, size)
            for level in levels if size <= 5000 else levels[-2:]:
                payload = _CODER.encode(data, {"coder": "lzma", "level": level})
                w.valid(f"{kind} {size} level {level & 0x1F}{'e' * bool(level & EXTREME)}", data, payload)

    # Every filter header and literal/position option on every kind of data.
    for kind, make in KINDS.items():
        data = make(rng, rng.choice((3000, 20 * KIB, 90 * KIB)))
        for header in HEADERS:
            for options in OPTIONS if kind in ("text", "x86", "mixed") else OPTIONS[:2]:
                payload = header + _lzma_raw(data, header, 6, options)
                w.valid(f"{kind} {len(data)} header {header.hex()} {options}", data, payload)
    for n in range(12):  # x86 conversions near the end of the block
        data = x86(rng, 64)[:50 + n] + bytes((0xE8, 0x10, 0x00, 0x00, 0x00))[:n % 6]
        w.valid(f"x86 tail {n}", data, b"\x01" + _lzma_raw(data, b"\x01", 6, None))

    # Several chunks, uncompressed chunks and state resets (LZMA2 chunks are at most 2 MiB).
    big = [("text", text(rng, 5 * MIB // 2)), ("random", rng.randbytes(MIB + MIB // 5)),
           ("mixed", mixed(rng, 3 * MIB)),
           ("alternating", b"".join(rng.randbytes(150 * KIB) + text(rng, 150 * KIB) for _ in range(4)))]
    if not quick:
        big += [("x86", x86(rng, 6 * MIB)), ("wave", wave(rng, 8 * MIB)), ("text", text(rng, 8 * MIB))]
    for kind, data in big:
        level = 9 | EXTREME if not quick and len(data) == 8 * MIB else 1 if quick else 6
        payload = _CODER.encode(data, {"coder": "lzma", "level": level})
        w.valid(f"{kind} {len(data)} level {level & 0x1F}", data, payload, corruptible=False)
        controls = {control if control < 0x80 else control & 0xE0 for _, control in
                    chunks(payload[1 + (payload[0] == 2):])}
        assert len(controls) > 1 or kind != "random", controls
        print(f"{kind} {len(data)}: LZMA2 controls {', '.join(f'{c:#x}' for c in sorted(controls))}")

    # Two raw streams spliced into one: dictionary reset (0xE0, 0x01) in the middle of a block.
    for first, second in [("text", "text"), ("random", "text"), ("text", "random"), ("x86", "mixed")]:
        a, b = KINDS[first](rng, 30 * KIB), KINDS[second](rng, 20 * KIB)
        payload = b"\x00" + _lzma_raw(a, b"\x00", 6, None)[:-1] + _lzma_raw(b, b"\x00", 6, None)
        w.valid(f"{first}+{second} dictionary reset", a + b, payload)

    # Continuations with lc = lp = pb = 0 decode the same without the dictionary reset:
    # 0xC0 (new properties and state) and 0xA0 (state only) keep the dictionary of the first part.
    plain_options = {"lc": 0, "lp": 0, "pb": 0}
    for n in range(6):
        a, b = text(rng, rng.randint(1, 9000)), text(rng, rng.randint(1, 9000))
        tail = _lzma_raw(b, b"\x00", 6, plain_options)
        assert tail[0] & 0xE0 == 0xE0
        head = b"\x00" + _lzma_raw(a, b"\x00", 6, plain_options)[:-1]
        w.valid(f"text continuation 0xC0 {n}", a + b, head + bytes((0xC0 | tail[0] & 0x1F,)) + tail[1:])
        w.valid(f"text continuation 0xA0 {n}", a + b,
                head + bytes((0xA0 | tail[0] & 0x1F,)) + tail[1:5] + tail[6:])
        a, b = text(rng, 5000), text(rng, 5000)
        tail = _lzma_raw(b, b"\x00", 6, None)
        head = b"\x00" + _lzma_raw(a, b"\x00", 6, None)[:-1]
        # Other properties, or no reset at all: the output differs (or is invalid), as in liblzma.
        for control in (0x80, 0xA0, 0xC0):
            body = tail[1:5] + tail[6:] if control != 0xC0 else tail[1:]
            w.differential(f"spliced text control {control:#x} {n}", head + bytes((control | tail[0] & 0x1F,)) + body,
                           10000)

    # Invalid payloads: every rule of the format (docs/format-v2.rst, lzma blocks).
    sample = text(rng, 4000)
    stream = _lzma_raw(sample, b"\x00", 6, None)
    good = b"\x00" + stream
    props = 1 + 5
    w.invalid("empty payload", b"", 0)
    for kind in (3, 4, 0x80, 0xFF):
        w.invalid(f"unknown filter {kind}", bytes((kind,)) + stream, len(sample))
    w.invalid("delta without distance", b"\x02", 0)
    w.invalid("no LZMA2 stream", b"\x00", 0)
    w.invalid("no end byte", good[:-1], len(sample))
    w.invalid("trailing zero", good + b"\x00", len(sample))
    w.invalid("trailing byte", good + b"x", len(sample))
    w.invalid("expected size too large", good, len(sample) + 1)
    w.invalid("expected size too small", good, len(sample) - 1)
    w.invalid("expected size zero", good, 0)
    w.invalid("empty stream, size one", b"\x00\x00", 1)
    w.invalid("uncompressed chunk without dictionary reset", b"\x00\x02\x00\x00x\x00", 1)
    w.invalid("LZMA chunk without dictionary reset", b"\x00" + bytes((0x80,)) + stream[1:], len(sample))
    w.invalid("properties chunk without dictionary reset", b"\x00" + bytes((0xC0,)) + stream[1:], len(sample))
    w.invalid("state reset without properties", b"\x00" + bytes((0xA0,)) + stream[1:5] + stream[6:], len(sample))
    w.invalid("LZMA chunk needs properties after an uncompressed one",
              b"\x00\x01\x00\x00x" + bytes((0xA0,)) + stream[1:5] + stream[6:], len(sample) + 1)
    w.invalid("LZMA chunk without reset needs properties",
              b"\x00\x01\x00\x00x" + bytes((0x80,)) + stream[1:5] + stream[6:], len(sample) + 1)
    for byte in (225, 255):
        w.invalid(f"properties byte {byte}", good[:props] + bytes((byte,)) + good[props + 1:], len(sample))
    for lc, lp in ((3, 2), (4, 1), (1, 4), (8, 4)):
        w.invalid(f"lc {lc} + lp {lp}", good[:props] + bytes((lp * 9 + lc,)) + good[props + 1:], len(sample))
    for control in (0x03, 0x10, 0x7F):
        w.invalid(f"control {control:#x}", good[:-1] + bytes((control,)) + b"\x00\x00x\x00", len(sample) + 1)
        w.invalid(f"first control {control:#x}", bytes((0, control)) + b"\x00\x00x\x00", 1)
    w.invalid("range coder starts with a nonzero byte", good[:props + 1] + b"\x01" + good[props + 2:], len(sample))
    w.invalid("compressed size one byte short", good[:3] + struct.pack(">H", struct.unpack_from(">H", good, 4)[0] - 1)
              + good[6:], len(sample))
    w.invalid("compressed size one byte long", good[:3] + struct.pack(">H", struct.unpack_from(">H", good, 4)[0] + 1)
              + good[6:], len(sample))
    w.invalid("uncompressed size one byte long", good[:2] + struct.pack(">H", struct.unpack_from(">H", good, 2)[0] + 1)
              + good[4:], len(sample) + 1)
    w.invalid("truncated chunk header", good[:4], len(sample))
    w.invalid("truncated properties", good[:6], len(sample))
    w.invalid("truncated chunk", good[:len(good) // 2], len(sample))
    w.invalid("truncated uncompressed chunk", b"\x00\x01\x00\x05abc", 6)
    lzma1 = lzma.compress(sample, format=lzma.FORMAT_RAW, filters=[{"id": lzma.FILTER_LZMA1, "preset": 6}])
    for extra in (0, 1):
        header = struct.pack(">BHHB", 0xE0, len(sample) - 1 + extra, len(lzma1) - 1, 0x5D)
        w.invalid(f"end-of-payload marker (size + {extra})", b"\x00" + header + lzma1 + b"\x00", len(sample) + extra)
    zeros_stream = _lzma_raw(bytes(3000), b"\x00", 6, None)
    w.invalid("match beyond the dictionary after a reset",
              b"\x00" + _lzma_raw(b"abc", b"\x00", 6, None)[:-1] + bytes((0x01,)) + b"\x00\x00z"
              + bytes((0x80,)) + zeros_stream[1:5] + zeros_stream[6:], 3 + 1 + 3000)

    # Random mutations; Python decides what the output must be.
    count = 1500 if quick else 8000
    mutations = 0
    while mutations < count:
        source, payload, size = rng.choice(w.sources)
        corrupt = bytearray(payload)
        roll = rng.random()
        target = size
        if roll < 0.35:
            pos = rng.randrange(len(corrupt))
            corrupt[pos] ^= 1 << rng.randrange(8)
            what = f"bit flip at {pos}"
        elif roll < 0.6:
            pos = rng.randrange(len(corrupt))
            corrupt[pos] = rng.randrange(256)
            what = f"byte set at {pos}"
        elif roll < 0.7:
            pos = rng.randrange(min(len(corrupt), 12))
            corrupt[pos] = rng.choice((0x00, 0x01, 0x02, 0x03, 0x80, 0xA0, 0xC0, 0xE0, 0xFF))
            what = f"header byte at {pos}"
        elif roll < 0.8:
            pos = rng.randrange(len(corrupt))
            del corrupt[pos:]
            what = f"truncated at {pos}"
        elif roll < 0.87:
            pos = rng.randrange(len(corrupt) + 1)
            corrupt[pos:pos] = rng.randbytes(rng.randint(1, 3))
            what = f"insertion at {pos}"
        elif roll < 0.94:
            pos = rng.randrange(len(corrupt))
            del corrupt[pos:pos + rng.randint(1, 3)]
            what = f"deletion at {pos}"
        else:
            target = max(0, size + rng.choice((-1, 1, -100, 100)))
            what = f"expected size {target}"
        corrupt = bytes(corrupt)
        if corrupt == payload and target == size:
            continue
        w.differential(f"{source}: {what}", corrupt, target)
        mutations += 1

    for kind, size in [("text", 2 * MIB)] if quick else [("text", 8 * MIB), ("x86", 8 * MIB), ("wave", 8 * MIB)]:
        data = KINDS[kind](rng, size)
        level = 6 if quick else 9 | EXTREME
        payload = _CODER.encode(data, {"coder": "lzma", "level": level})
        file = f"bench_{kind}.lzma"
        (root / file).write_bytes(payload)
        w.manifest["bench"].append({"file": file, "plain": w.plain(data), "size": size,
                                    "source": f"{kind} level {level & 0x1F}, filter {payload[0]}, "
                                              f"ratio {size / len(payload):.2f}"})

    (root / "manifest.json").write_text(json.dumps(w.manifest, indent=1))
    m = w.manifest
    accepted = sum(c["python_sha256"] is not None for c in m["corrupt"])
    filters = sorted({v["filter"] for v in m["valid"]})
    print(f"{len(m['valid'])} valid ({', '.join(filters)}), {len(m['invalid'])} invalid, "
          f"{len(m['corrupt'])} corrupt ({accepted} accepted by Python), {len(m['bench'])} bench")


if __name__ == "__main__":
    main()
