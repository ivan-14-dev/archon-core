#!/usr/bin/env python3
"""Generate zstd test vectors for archon/tests/js/zstd_test.mjs.

Usage: python3 make_zstd_vectors.py [--quick] OUTDIR

--quick skips most large frames and levels (for the regular unit test run).

compression.zstd (Python >= 3.14) or backports.zstd, and the ARCHON sources. Writes OUTDIR/manifest.json:

  {"valid":   [{"file", "plain", "size", "level", "blocks", "window"}],
   "invalid": [{"file", "size", "reason", "structural"}],
   "corrupt": [{"file", "size", "source", "python_sha256"}],
   "bench":   [{"file", "plain", "size", "level"}]}

Paths are relative to OUTDIR. "structural" invalid vectors must also be rejected by zstdFrameInfo.
"corrupt" vectors are random corruptions of valid frames; python_sha256 is the SHA-256 of the output
ARCHON's Python decoder (archon/core/entropy_coder.py rules) accepts, or null if it rejects the input.
"""

import hashlib
import json
import random
import sys
from pathlib import Path

try:
    from compression import zstd
except ImportError:  # Python < 3.14
    from backports import zstd

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from archon.core.entropy_coder import EntropyCoder  # noqa: E402

_CODER = EntropyCoder()

KIB = 1024
MIB = 1024 * KIB
MAGIC = b"\x28\xb5\x2f\xfd"
LEVELS = (-5, -1, 1, 3, 6, 9, 15, 19, 22)
SMALL_SIZES = (0, 1, 2, 100, 4 * KIB, 128 * KIB - 1, 128 * KIB, 128 * KIB + 1)
CP = zstd.CompressionParameter

WORDS = (
    "the of and to in is was that for on with as by at from this be are or an it which archon block "
    "frame codec stream window offset literal sequence huffman table decoder encoder protocol segment "
    "player buffer chunk index manifest compress lossless entropy checksum header payload video audio "
    "time network server client request response error status ready pending complete"
).split()


def text(rng, n):
    out, size = [], 0
    while size < n:
        line = " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 18)))
        line = line.capitalize() + rng.choice((".", ".", "!", "?", ",")) + rng.choice(("\n", " ", " "))
        out.append(line)
        size += len(line)
    return "".join(out).encode()[:n]


def logs(rng, n):
    out, size, t = [], 0, 1_700_000_000.0
    while size < n:
        t += rng.random() * 0.2
        if rng.random() < 0.6:
            line = json.dumps({
                "ts": round(t, 3), "level": rng.choice(("INFO", "DEBUG", "WARN")),
                "block": rng.randint(0, 99999), "offset": rng.randint(0, 2**40),
                "coder": rng.choice(("zstd", "zlib", "raw")), "size": rng.randint(0, 8 * MIB),
                "sha256": rng.randbytes(32).hex(), "msg": " ".join(rng.choices(WORDS, k=rng.randint(2, 8))),
            }, separators=(",", ":"))
        else:
            line = (f"2025-01-{rng.randint(1, 28):02d}T{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}:"
                    f"{t % 60:06.3f}Z archon[{rng.randint(100, 999)}] {rng.choice(WORDS)}: "
                    f"segment={rng.randint(0, 5000)} bytes={rng.randint(0, 1 << 20)} ok")
        out.append(line + "\n")
        size += len(line) + 1
    return "".join(out).encode()[:n]


def mixed(rng, n):
    out = bytearray()
    while len(out) < n:
        kind = rng.randrange(4)
        k = rng.randint(16, 4096)
        if kind == 0:
            out += text(rng, k)
        elif kind == 1:
            out += rng.randbytes(k)
        elif kind == 2:
            out += b"".join(rng.randint(0, 1000).to_bytes(4, "little") for _ in range(k // 4))
        else:
            out += bytes([rng.randrange(256)]) * k
    return bytes(out[:n])


def skewed(rng, n):
    # Huffman-friendly bytes with few matches: exercises large compressed literal sections.
    alphabet = bytes(rng.sample(range(256), 40))
    weights = [1.0 / (i + 1) for i in range(len(alphabet))]
    return bytes(rng.choices(alphabet, weights, k=n))


def long_repeats(rng, n):
    # Random data that repeats earlier regions from far away (up to the whole output).
    out = bytearray(rng.randbytes(min(n, 64 * KIB)))
    while len(out) < n:
        k = rng.randint(256, 64 * KIB)
        if rng.random() < 0.85:
            start = rng.randrange(0, max(1, len(out) - k)) if len(out) > k else 0
            out += out[start:start + k]
        else:
            out += rng.randbytes(k)
    return bytes(out[:n])


def tiny_matches(rng, n):
    # Two-letter alphabet: many very short sequences per block (3-byte Number_of_Sequences form).
    return bytes(rng.choice(b"ab") for _ in range(n))


KINDS = {
    "zeros": lambda rng, n: bytes(n),
    "random": lambda rng, n: rng.randbytes(n),
    "text": text,
    "logs": logs,
    "mixed": mixed,
    "skewed": skewed,
    "longrep": long_repeats,
}


def walk(frame):
    """Return (blocks, window) of a valid frame (independent of the JS decoder)."""
    fhd = frame[4]
    single, fcs_flag = fhd & 0x20, fhd >> 6
    pos = 5
    window = None
    if not single:
        wd = frame[5]
        base = 1 << (10 + (wd >> 3))
        window = base + (base // 8) * (wd & 7)
        pos += 1
    fcs_size = (1 if single else 0, 2, 4, 8)[fcs_flag]
    content = int.from_bytes(frame[pos:pos + fcs_size], "little") + (256 if fcs_size == 2 else 0)
    pos += fcs_size
    blocks = 0
    while True:
        header = int.from_bytes(frame[pos:pos + 3], "little")
        pos += 3 + (1 if (header >> 1) & 3 == 1 else header >> 3)
        blocks += 1
        if header & 1:
            break
    assert pos == len(frame)
    return blocks, content if single else window


def reference(frame, size):
    """ARCHON's Python zstd decoder (archon/core/entropy_coder.py): bytes, or None when rejected."""
    try:
        return EntropyCoder.decode(_CODER, frame, size, {"coder": "zstd"})
    except ValueError:
        return None


def streamed(data, options, chunks, rng, pledge=True):
    """Compress with ZstdCompressor in several chunks, flushing blocks in between."""
    compressor = zstd.ZstdCompressor(options={CP.checksum_flag: 0, **options})
    if pledge:
        compressor.set_pledged_input_size(len(data))
    cuts = sorted(rng.randrange(len(data) + 1) for _ in range(chunks - 1))
    parts, last = [], 0
    for cut in cuts:
        mode = compressor.FLUSH_BLOCK if rng.random() < 0.7 else compressor.CONTINUE
        parts.append(compressor.compress(data[last:cut], mode))
        last = cut
    parts.append(compressor.compress(data[last:], compressor.FLUSH_FRAME))
    return b"".join(parts)


class Writer:
    def __init__(self, root):
        self.root = root
        self.manifest = {"valid": [], "invalid": [], "corrupt": [], "bench": []}
        self.plains = {}
        self.sources = []

    def plain(self, name, data):
        if name not in self.plains:
            self.plains[name] = f"{name}.bin"
            (self.root / self.plains[name]).write_bytes(data)
        return self.plains[name]

    def valid(self, name, plain_name, data, frame, level, corruptible=True):
        assert zstd.get_frame_info(frame).decompressed_size == len(data), name
        assert reference(frame, len(data)) == data, name
        blocks, window = walk(frame)
        file = f"{name}.zst"
        (self.root / file).write_bytes(frame)
        entry = {"file": file, "plain": self.plain(plain_name, data), "size": len(data), "level": level,
                 "blocks": blocks, "window": window}
        self.manifest["valid"].append(entry)
        if corruptible and 16 <= len(frame) <= 160 * KIB:
            self.sources.append((name, frame, len(data)))
        return entry

    def invalid(self, name, frame, size, reason, structural, python_rejects=True):
        if python_rejects is not None:
            assert (reference(frame, size) is None) == python_rejects, name
        file = f"invalid_{name}.zst"
        (self.root / file).write_bytes(frame)
        entry = {"file": file, "size": size, "reason": reason, "structural": structural}
        self.manifest["invalid"].append(entry)


def header(fcs, window_descriptor=None, fhd_extra=0):
    """Craft a frame header: single segment when window_descriptor is None, 4-byte FCS otherwise."""
    if window_descriptor is None:
        return MAGIC + bytes([0xA0 | fhd_extra]) + fcs.to_bytes(4, "little")
    return MAGIC + bytes([0x80 | fhd_extra, window_descriptor]) + fcs.to_bytes(4, "little")


def block(kind, size, last, content):
    return (size << 3 | kind << 1 | int(last)).to_bytes(3, "little") + content


def main():
    args = sys.argv[1:]
    quick = "--quick" in args
    args = [arg for arg in args if arg != "--quick"]
    if len(args) != 1:
        sys.exit("usage: make_zstd_vectors.py [--quick] OUTDIR")
    root = Path(args[0])
    levels = (-1, 1, 3, 19) if quick else LEVELS
    root.mkdir(parents=True, exist_ok=True)
    w = Writer(root)
    rng = random.Random(8878)
    datasets = {}

    def data(kind, size):
        key = (kind, size)
        if key not in datasets:
            datasets[key] = KINDS[kind](random.Random(f"{kind}-{size}"), size)
        return datasets[key]

    # One-shot frames (single segment) at every level.
    for size in SMALL_SIZES + (() if quick else (1 * MIB,)):
        for kind in KINDS:
            for level in levels:
                d = data(kind, size)
                w.valid(f"{kind}_{size}_l{level}", f"{kind}_{size}", d, zstd.compress(d, level), level)
    big = [("text", (1, 3, 19, 22)), ("logs", (-5, 3, 19)), ("longrep", (1, 9)), ("skewed", (3,)),
           ("mixed", (6,)), ("zeros", (3,)), ("random", (1,))]
    if quick:
        big = [("text", (3,)), ("longrep", (1,))]
    for kind, levels in big:
        for level in levels:
            d = data(kind, 8 * MIB)
            entry = w.valid(f"{kind}_8m_l{level}", f"{kind}_{8 * MIB}", d, zstd.compress(d, level), level)
            if kind == "text" and level in (1, 3, 19):
                w.manifest["bench"].append({k: entry[k] for k in ("file", "plain", "size", "level")})
    d = tiny_matches(random.Random(7), 1 * MIB)
    for level in (-1, 1, 3, 19):
        w.valid(f"tiny_matches_l{level}", "tiny_matches", d, zstd.compress(d, level), level)

    # Streamed multi-block frames: repeated tables, treeless literals, offsets across blocks, and
    # non-single-segment frames with small windows (Block_Maximum_Size below 128 KiB).
    for i, (kind, size, level, extra) in enumerate([
        ("text", 300 * KIB, 3, {}), ("text", 1 * MIB, 19, {}), ("logs", 600 * KIB, 1, {}),
        ("logs", 1 * MIB, 22, {}), ("mixed", 700 * KIB, 6, {}), ("skewed", 400 * KIB, 9, {}),
        ("longrep", 2 * MIB, 3, {}), ("text", 200 * KIB, -1, {}), ("logs", 150 * KIB, 15, {}),
        ("text", 1 * MIB, 3, {CP.window_log: 10}), ("logs", 300 * KIB, 9, {CP.window_log: 12}),
        ("mixed", 1 * MIB, 1, {CP.window_log: 17}), ("text", 3 * MIB, 6, {CP.window_log: 20}),
        ("longrep", 8 * MIB, 3, {CP.window_log: 23, CP.enable_long_distance_matching: 1}),
        ("logs", 8 * MIB, 19, {CP.window_log: 23}),
    ]):
        if quick and size > 3 * MIB:
            continue
        d = data(kind, size)
        frame = streamed(d, {CP.compression_level: level, **extra}, 2 + i % 7, rng)
        w.valid(f"stream{i}_{kind}_l{level}", f"{kind}_{size}", d, frame, level)

    # Hand-made valid frames: 8 MiB window with raw and RLE blocks, empty raw blocks.
    frame = header(300, 13 << 3) + block(1, 100, False, b"\x07") + block(0, 0, False, b"") \
        + block(0, 200, True, bytes(range(200)))
    w.valid("crafted_window_8m", "crafted_window_8m", b"\x07" * 100 + bytes(range(200)), frame, None)

    # Invalid frames.
    d = data("text", 4 * KIB)
    good = zstd.compress(d, 3)
    n = len(d)
    w.invalid("checksum", zstd.compress(d, options={CP.compression_level: 3, CP.checksum_flag: 1}), n,
              "Content_Checksum_flag set", True)
    w.invalid("no_fcs_stream", streamed(d, {CP.compression_level: 3}, 3, rng, pledge=False), n,
              "streamed without pledged size: no Frame_Content_Size", True)
    w.invalid("no_fcs_flag", zstd.compress(d, options={CP.compression_level: 3, CP.content_size_flag: 0}), n,
              "content_size_flag=0", True)
    samples = [text(random.Random(i), 2000) for i in range(200)]
    trained = zstd.train_dict(samples, 8 * KIB)
    w.invalid("dictionary", zstd.compress(d, 3, zstd_dict=trained), n,
              "trained dictionary with Dictionary_ID", True)
    w.invalid("dictionary_no_id", zstd.compress(d, options={CP.compression_level: 3, CP.dict_id_flag: 0},
                                                zstd_dict=trained), n,
              "dictionary frame without Dictionary_ID (references dictionary content)", False)
    raw_dict = zstd.ZstdDict(text(random.Random(99), 16 * KIB), is_raw=True)
    w.invalid("raw_dictionary", zstd.compress(d, 3, zstd_dict=raw_dict), n,
              "raw content dictionary: offsets before the start of the frame", False)
    w.invalid("dict_id_zero", good[:4] + bytes([good[4] | 1, 0]) + good[5:], n,
              "Dictionary_ID field of 0", True)
    w.invalid("reserved_bit", good[:4] + bytes([good[4] | 8]) + good[5:], n, "reserved descriptor bit", True)
    w.invalid("trailing_zero", good + b"\x00", n, "trailing byte", True)
    w.invalid("trailing_junk", good + b"junk", n, "trailing bytes", True)
    w.invalid("two_frames", good + good, n, "two concatenated frames", True)
    w.invalid("two_frames_double_size", good + good, 2 * n, "two concatenated frames", True)
    skippable = b"\x50\x2a\x4d\x18" + (4).to_bytes(4, "little") + b"skip"
    w.invalid("skippable", skippable, 0, "skippable frame", True)
    w.invalid("skippable_then_frame", skippable + good, n, "skippable frame before the frame", True)
    w.invalid("frame_then_skippable", good + skippable, n, "skippable frame after the frame", True)
    w.invalid("bad_magic", b"\x29" + good[1:], n, "bad magic", True)
    for cut in sorted({0, 3, 4, 5, 6, 8, 9, 12, len(good) // 2, len(good) - 2, len(good) - 1}):
        w.invalid(f"truncated_{cut}", good[:cut], n, f"truncated to {cut} bytes", True)
    multi = streamed(data("logs", 300 * KIB), {CP.compression_level: 3}, 5, random.Random(5))
    for cut in (len(multi) // 3, len(multi) // 2, len(multi) - 3):
        w.invalid(f"truncated_multi_{cut}", multi[:cut], 300 * KIB,
                  f"multi-block frame truncated to {cut}", True)
    for delta in (-1, 1, n):
        w.invalid(f"wrong_size_{delta:+d}", good, n + delta, f"expected size off by {delta}", False)
    empty = zstd.compress(b"", 3)
    w.invalid("empty_wrong_size", empty, 1, "empty frame, expected 1 byte", False)
    payload = block(0, 100, True, bytes(100))
    # libzstd's single-pass path (taken when the output buffer fits the frame) checks neither
    # window_log_max nor Block_Maximum_Size, so ARCHON's Python reader checks both itself.
    w.invalid("window_16m", header(100, 14 << 3) + payload, 100, "Window_Size 16 MiB", True)
    w.invalid("window_9m", header(100, 13 << 3 | 1) + payload, 100, "Window_Size 9 MiB", True)
    w.invalid("window_huge", header(100, 0xFF) + payload, 100, "Window_Size 3.75 TiB", True)
    w.invalid("fcs_9m", header(9 * MIB) + payload, 9 * MIB, "Frame_Content_Size 9 MiB", True)
    w.invalid("fcs_too_small", header(50) + payload, 50, "raw block larger than Frame_Content_Size", True)
    w.invalid("fcs_too_large", header(150) + payload, 150, "frame ends before Frame_Content_Size", False)
    w.invalid("reserved_block", header(100) + block(3, 100, True, bytes(100)), 100,
              "reserved block type", True)
    w.invalid("block_over_window", header(1025, 0) + block(0, 1025, True, bytes(1025)), 1025,
              "raw block larger than a 1 KiB window", True)
    w.invalid("rle_over_window", header(1025, 0) + block(1, 1025, True, b"\x01"), 1025,
              "RLE block larger than a 1 KiB window", True)
    big_raw = block(0, 128 * KIB + 1, True, bytes(128 * KIB + 1))
    w.invalid("block_over_128k", header(128 * KIB + 1, 10 << 3) + big_raw, 128 * KIB + 1,
              "raw block over 128 KiB", True)
    w.invalid("no_last_block", header(100) + block(0, 100, False, bytes(100)), 100,
              "missing last block", True)
    w.invalid("compressed_block_1_byte", header(1) + block(2, 1, True, b"\x00"), 1, "1-byte compressed block",
              True)
    w.invalid("literals_over_fcs", header(3, 0) + block(2, 6, True, bytes([4 << 3, 1, 2, 3, 4, 0])), 3,
              "literals size larger than the frame", False)

    # Random corruptions of small and medium valid frames: Python decides what the output must be.
    count = 0
    while count < 320:
        name, frame, size = rng.choice(w.sources)
        corrupt = bytearray(frame)
        pos = rng.randrange(min(len(frame), 24)) if rng.random() < 0.25 else rng.randrange(len(frame))
        if rng.random() < 0.6:
            corrupt[pos] ^= 1 << rng.randrange(8)
        else:
            corrupt[pos] = rng.randrange(256)
        corrupt = bytes(corrupt)
        if corrupt == frame:
            continue
        out = reference(corrupt, size)
        file = f"corrupt_{count}.zst"
        (root / file).write_bytes(corrupt)
        digest = None if out is None else hashlib.sha256(out).hexdigest()
        w.manifest["corrupt"].append({"file": file, "size": size, "source": f"{name} byte {pos}",
                                      "python_sha256": digest})
        count += 1

    (root / "manifest.json").write_text(json.dumps(w.manifest, indent=1))
    m = w.manifest
    ok = sum(c["python_sha256"] is not None for c in m["corrupt"])
    print(f"{len(m['valid'])} valid, {len(m['invalid'])} invalid, {len(m['corrupt'])} corrupt "
          f"({ok} accepted by Python) vectors written to {root}")


if __name__ == "__main__":
    main()
