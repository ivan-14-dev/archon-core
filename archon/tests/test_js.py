"""Cross-language tests of the JavaScript codec (archon/web/static/archon.js).

Python writes valid, live-style and corrupted archives plus a manifest; the
Node script archon/tests/js/archon_js_test.mjs decodes them with archon.js in
several chunkings and verification modes, then writes archives of its own that
Python must decode. Skipped unless Node.js >= 20 is installed.
"""

import hashlib
import json
import math
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

import archon
from archon.codec import Decompressor
from archon.core.entropy_coder import LZMA_AVAILABLE, _lzma_raw, _zstd, resolve_codec
from archon.format.container import ArchonContainer, _Encoder


TESTS = Path(__file__).resolve().parent
SCRIPT = TESTS / "js" / "archon_js_test.mjs"
REFERENCE_VECTORS = {
    "v2-empty": b"",
    "v2-raw": b"ARCHON v2\n\x00\xff",
    "v2-mixed": b"hello " * 16 + bytes(range(16)),
}
WORDS = ["archon", "stream", "block", "zlib", "été", "naïve", "flux", "données", "live", "player"]


def node_executable():
    node = shutil.which("node")
    if node is None:
        return None
    try:
        version = subprocess.run(
            [node, "--version"], capture_output=True, text=True, timeout=30, check=True,
        ).stdout
        major = int(version.strip().lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return node if major >= 20 else None


def text_bytes(size, seed):
    rng = random.Random(seed)
    lines = []
    total = index = 0
    while total < size:
        line = f"{index:06d} {' '.join(rng.choice(WORDS) for _ in range(8))}\n".encode()
        lines.append(line)
        total += len(line)
        index += 1
    return b"".join(lines)[:size]


def hand_built(header_metadata, frames=(), flags=0):
    """Archive with correct checksums from literal parts: (codec, original size, payload, metadata)."""
    header = struct.pack("<8sHHI", b"ARCHON\x00\x02", 2, flags, len(header_metadata)) + header_metadata
    body = header + hashlib.sha256(header).digest()
    digest = hashlib.sha256(body)
    original = 0
    for index, (codec, original_size, payload, metadata) in enumerate(frames):
        record = struct.pack(
            "<4sQB3xIIII32s", b"BLK2", index, codec, 0, original_size, len(payload),
            len(metadata), hashlib.sha256(payload).digest(),
        ) + metadata
        digest.update(record if flags & 1 else record + payload)  # flag 1: digest chain
        body += record + payload
        original += original_size
    footer = struct.pack("<4sQQQ", b"END2", len(frames), original, len(body) + 60)
    digest.update(footer)
    return body + footer + digest.digest()


def first_frame_offset(archive):
    return 16 + struct.unpack_from("<I", archive, 12)[0] + 32


class _Fixtures:
    def __init__(self, folder):
        self.folder = folder
        self.entries = []

    def add(self, name, archive, original=None, error=None, error_blocks="same", **expected):
        (self.folder / f"{name}.archon").write_bytes(archive)
        self.entries.append({
            "name": name,
            "file": f"{name}.archon",
            "size": None if original is None else len(original),
            "sha256": None if original is None else hashlib.sha256(original).hexdigest(),
            "error": error,
            "error_blocks": error if error_blocks == "same" else error_blocks,
            **expected,
        })


def build_fixtures(folder):
    fixtures = _Fixtures(folder)
    codec = resolve_codec()
    default_header = {"block_size": 65536, "codec": codec, "mode": "balanced"}

    text = text_bytes(300_000, 1)
    fixtures.add("text", archon.compress(text, block_size=65536), text, blocks=5,
                 header_metadata=default_header, block_ids=[str(i) for i in range(5)],
                 codecs=[codec] * 5, frames=True)
    fixtures.add("text-zlib", archon.compress(text, block_size=65536, codec="zlib"), text, blocks=5,
                 header_metadata={**default_header, "codec": "zlib"}, codecs=["zlib"] * 5, frames=True)
    noise = random.Random(2).randbytes(300_000)
    fixtures.add("random", archon.compress(noise, block_size=131072), noise, blocks=3,
                 codecs=["raw"] * 3, frames=True)
    fixtures.add("empty", archon.compress(b""), b"", blocks=0,
                 header_metadata={"block_size": 1048576, "codec": codec, "mode": "balanced"})

    small = text_bytes(200_000, 3)
    compressor = archon.Compressor("fast", block_size=4096)
    parts = [compressor.compress(small[i:i + 10_000]) for i in range(0, len(small), 10_000)]
    fixtures.add("small-blocks", b"".join(parts) + compressor.flush(), small, blocks=49,
                 header_metadata={"block_size": 4096, "codec": codec, "mode": "fast"}, frames=True)

    rng = random.Random(4)
    base = text_bytes(1 << 20, 5)
    big = b"".join(base[i * 4096:i * 4096 + 786432] + rng.randbytes(262144) for i in range(16))
    fixtures.add("big", archon.compress(big, mode="fast"), big, blocks=16, speed=True)
    fixtures.add("big-zlib", archon.compress(big, mode="fast", codec="zlib"), big, blocks=16, speed=True)

    live_header = {"codec": "zlib", "live": True, "title": "été ✓"}
    payload = text_bytes(3000, 6)
    big_id = 2 ** 63 + 5
    encoder = _Encoder(live_header)
    live = b"".join([
        encoder.header(),
        *encoder.block(payload, len(payload), "raw", 42, metadata={"key": True}),
        *encoder.block(b"", 0, "raw", 7),
        *encoder.block(zlib.compress(payload), len(payload), "zlib", big_id,
                       metadata={"time": 1764251234567, "key": False}),
        *encoder.block(zlib.compress(b""), 0, "zlib", 3, pipeline_id=9, metadata={"init": True}),
        *encoder.footer(),
    ])
    fixtures.add("live", live, payload * 2, blocks=4, header_metadata=live_header,
                 block_ids=["42", "7", str(big_id), "3"], codecs=["raw", "raw", "zlib", "zlib"],
                 block_metadata=[{"key": True}, {}, {"time": 1764251234567, "key": False}, {"init": True}],
                 frames=True)

    for name, original in REFERENCE_VECTORS.items():
        archive = bytes.fromhex((TESTS / "fixtures" / f"{name}.hex").read_text())
        fixtures.add(name, archive, original)

    spelled = b' { "b" : [1, 2.5, {"a": null}], "a": "\\u00e9", "s": "}{\\"[,", "o": {"k": 1}, "p": {"k": 2} } '
    fixtures.add("json-spelling", hand_built(spelled, [(0, 3, b"abc", b' {"k" : [ ] } ')]), b"abc",
                 header_metadata={"b": [1, 2.5, {"a": None}], "a": "é", "s": '}{"[,', "o": {"k": 1}, "p": {"k": 2}},
                 block_metadata=[{"k": []}])

    corrupt_base_original = text_bytes(20_000, 7)
    corrupt_base = archon.compress(corrupt_base_original, block_size=4096)
    frame = first_frame_offset(corrupt_base)

    def corrupt(name, error, error_blocks="same", **changes):
        data = bytearray(corrupt_base)
        for position, value in changes.get("set", {}).items():
            data[position if position >= 0 else len(data) + position] = value
        for position in changes.get("flip", ()):
            data[position] ^= 1
        fixtures.add(name, changes.get("raw", bytes(data)), corrupt_base_original, error, error_blocks)

    corrupt("corrupt-payload", "block checksum mismatch", flip=[frame + 64 + 5])
    corrupt("corrupt-header", "header checksum mismatch", flip=[18])
    corrupt("corrupt-footer-checksum", "archive checksum mismatch", None, flip=[len(corrupt_base) - 1])
    corrupt("corrupt-pipeline-id", "archive checksum mismatch", None, flip=[frame + 16])
    corrupt("corrupt-footer-count", "block count mismatch", flip=[len(corrupt_base) - 60 + 4])
    corrupt("truncated-footer", "Truncated", raw=corrupt_base[:-10])
    corrupt("truncated-block", "Truncated", raw=corrupt_base[:len(corrupt_base) // 2])
    corrupt("truncated-header", "Truncated", raw=corrupt_base[:30])
    corrupt("trailing-byte", "Trailing bytes", raw=corrupt_base + b"\x00")
    corrupt("bad-marker", "Invalid ARCHON block marker", raw=corrupt_base[:frame] + b"BLK3" + corrupt_base[frame + 4:])
    corrupt("bad-version", "only v2 is supported", set={8: 1})
    corrupt("bad-header-flags", "header flags", set={10: 2})
    corrupt("bad-block-flags", "Unsupported block flags", set={frame + 13: 1})
    corrupt("bad-codec", "wire codec", set={frame + 12: 4})
    # Clearing the digest chain flag (header checksum recomputed) changes what
    # the archive checksum must cover, so the footer no longer matches.
    unchained = bytearray(corrupt_base)
    unchained[10] = 0
    header_end = frame - 32
    unchained[header_end:frame] = hashlib.sha256(unchained[:header_end]).digest()
    corrupt("chain-flag-cleared", "archive checksum mismatch", None, raw=bytes(unchained))
    corrupt("oversized-block", "original block size", set={frame + 22: 0x80, frame + 23: 0})

    fixtures.add("duplicate-key", hand_built(b'{"a":1,"a":2}'), b"", "duplicate key")
    fixtures.add("escaped-duplicate-key", hand_built(b'{"a":1,"\\u0061":2}'), b"", "duplicate key")
    fixtures.add("nested-duplicate-key", hand_built(b"{}", [(0, 1, b"x", b'{"x":[{"k":1,"k":2}]}')]),
                 b"x", "duplicate key")
    fixtures.add("non-finite-number", hand_built(b'{"a":1e999}'), b"", "non-finite")
    fixtures.add("non-object-metadata", hand_built(b"[1]"), b"", "JSON object")
    fixtures.add("invalid-utf8", hand_built(b'{"a":"\xff"}'), b"", "Invalid JSON metadata")
    fixtures.add("utf8-bom", hand_built(b"\xef\xbb\xbf{}"), b"", "Invalid JSON metadata")

    sample = text_bytes(5000, 8)
    stream = zlib.compress(sample)
    for name, frame_spec in {
        "zlib-trailing-junk": (1, len(sample), stream + b"junk"),
        "zlib-concatenated": (1, len(sample), stream + stream),
        "zlib-too-short": (1, len(sample) + 1, stream),
        "zlib-too-long": (1, len(sample) - 1, stream),
        "zlib-truncated": (1, len(sample), stream[:-6]),
        "zlib-raw-deflate": (1, len(sample), zlib.compress(sample, wbits=-15)),
    }.items():
        fixtures.add(name, hand_built(b"{}", [(*frame_spec, b"{}")]), sample, "Invalid zlib block")

    if _zstd is not None:
        frame_zstd = _zstd.compress(sample, 3)
        fixtures.add("zstd-block", hand_built(b"{}", [(2, len(sample), frame_zstd, b"{}")], flags=1),
                     sample, codecs=["zstd"])
        with_checksum = _zstd.compress(sample, options={_zstd.CompressionParameter.checksum_flag: 1})
        streamed = _zstd.ZstdCompressor()
        no_size = streamed.compress(sample) + streamed.flush()
        skippable = b"\x50\x2a\x4d\x18" + struct.pack("<I", 1) + b"x"
        for name, frame_spec in {
            "zstd-trailing-junk": (2, len(sample), frame_zstd + b"junk"),
            "zstd-concatenated": (2, len(sample), frame_zstd + frame_zstd),
            "zstd-too-short": (2, len(sample) + 1, frame_zstd),
            "zstd-too-long": (2, len(sample) - 1, frame_zstd),
            "zstd-truncated": (2, len(sample), frame_zstd[:-6]),
            "zstd-checksum-flag": (2, len(sample), with_checksum),
            "zstd-no-content-size": (2, len(sample), no_size),
            "zstd-skippable-prefix": (2, len(sample), skippable + frame_zstd),
            "zstd-reserved-bit": (2, len(sample), frame_zstd[:4] + bytes([frame_zstd[4] | 0x08]) + frame_zstd[5:]),
        }.items():
            fixtures.add(name, hand_built(b"{}", [(*frame_spec, b"{}")]), sample, "Invalid zstd block")

    if LZMA_AVAILABLE:
        # Smooth 16-bit stereo samples: boost picks the delta filter for these blocks.
        wave = b"".join(struct.pack("<hh", int(9000 * math.sin(i / 40)), int(7000 * math.cos(i / 57)))
                        for i in range(40_000))
        boost = archon.compress(wave + sample, "boost", block_size=80_000)
        filters = {boost[info.offset + 64 + struct.unpack_from("<I", boost, info.offset + 28)[0]]
                   for info in ArchonContainer.deserialize(boost).blocks}
        assert filters == {0, 2}, filters
        fixtures.add("lzma-boost", boost, wave + sample, codecs=["lzma"] * 3,
                     header_metadata={"block_size": 80_000, "codec": "lzma", "mode": "boost"})
        frame_lzma = b"\x00" + _lzma_raw(sample, b"\x00", 6, None)
        for name, frame_spec in {
            "lzma-trailing-junk": (3, len(sample), frame_lzma + b"junk"),
            "lzma-too-short": (3, len(sample) + 1, frame_lzma),
            "lzma-too-long": (3, len(sample) - 1, frame_lzma),
            "lzma-truncated": (3, len(sample), frame_lzma[:-6]),
            "lzma-unknown-filter": (3, len(sample), b"\x03" + frame_lzma[1:]),
            "lzma-no-dictionary-reset": (3, 1, b"\x00\x02\x00\x00x\x00"),
        }.items():
            fixtures.add(name, hand_built(b"{}", [(*frame_spec, b"{}")]), sample, "Invalid lzma block")
    return fixtures.entries


class JavaScriptCodecTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        node = node_executable()
        if node is None:
            raise unittest.SkipTest("Node.js >= 20 is required for the archon.js tests")
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.folder = Path(temporary.name)
        cls.fixtures = build_fixtures(cls.folder)
        (cls.folder / "manifest.json").write_text(json.dumps({"fixtures": cls.fixtures}), encoding="utf-8")
        try:
            cls.result = subprocess.run(
                [node, str(SCRIPT), str(cls.folder)], capture_output=True, text=True,
                timeout=300, encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            cls.result = subprocess.CompletedProcess(exc.cmd, -1, exc.stdout or "", "timeout after 300 s")
        cls.output = f"node exit {cls.result.returncode}\n--- stdout\n{cls.result.stdout}\n--- stderr\n{cls.result.stderr}"
        report = [line for line in cls.result.stdout.splitlines() if line.startswith(("THROUGHPUT", "SUMMARY"))]
        if report:
            sys.stderr.write("".join(f"\n  {line}" for line in report) + "\n")

    def test_fixtures_agree_with_python_reader(self):
        for fixture in self.fixtures:
            with self.subTest(fixture=fixture["name"]):
                archive = (self.folder / fixture["file"]).read_bytes()
                if fixture["error"]:
                    with self.assertRaises(ValueError):
                        archon.decompress(archive)
                else:
                    restored = archon.decompress(archive)
                    self.assertEqual(hashlib.sha256(restored).hexdigest(), fixture["sha256"])

    def test_node_suite_passes(self):
        self.assertEqual(self.result.returncode, 0, self.output)
        self.assertRegex(self.result.stdout, r"(?m)^SUMMARY: \d+ checks, 0 failures$", self.output)

    def test_python_decodes_javascript_archives(self):
        manifest_path = self.folder / "js-manifest.json"
        self.assertTrue(manifest_path.exists(), self.output)
        outputs = json.loads(manifest_path.read_text(encoding="utf-8"))["archives"]
        self.assertGreaterEqual(len(outputs), 10, self.output)
        for entry in outputs:
            with self.subTest(archive=entry["file"]):
                archive = (self.folder / entry["file"]).read_bytes()
                restored = archon.decompress(archive)
                self.assertEqual(len(restored), entry["size"])
                self.assertEqual(hashlib.sha256(restored).hexdigest(), entry["sha256"])
                decompressor = Decompressor()
                decompressor.decompress(archive)
                decompressor.flush()
                self.assertEqual(decompressor.metadata, entry["header_metadata"])
                self.assertEqual(decompressor.summary["block_count"], entry["blocks"])
                size = struct.unpack_from("<I", archive, 12)[0]
                self.assertEqual(archive[16:16 + size], ArchonContainer._metadata_bytes(entry["header_metadata"]))
                blocks = ArchonContainer.deserialize(archive).blocks
                if "block_ids" in entry:
                    self.assertEqual([str(info.block_id) for info in blocks], entry["block_ids"])
                if "block_metadata" in entry:
                    self.assertEqual([info.metadata for info in blocks], entry["block_metadata"])
                if "codecs" in entry:
                    self.assertEqual([info.codec for info in blocks], entry["codecs"])


def ebml(element_id, payload=b"", unknown=False):
    if unknown:
        return element_id + b"\x01\xff\xff\xff\xff\xff\xff\xff" + payload
    length = next(n for n in range(1, 9) if len(payload) < (1 << (7 * n)) - 1)
    return element_id + ((1 << (7 * length)) | len(payload)).to_bytes(length, "big") + payload


CLUSTER = b"\x1f\x43\xb6\x75"
WEBM_HEADER = (
    ebml(b"\x1a\x45\xdf\xa3", ebml(b"\x42\x82", b"webm")) + ebml(b"\x18\x53\x80\x67", unknown=True)
    + ebml(b"\x15\x49\xa9\x66", ebml(b"\x2a\xd7\xb1", (10 ** 6).to_bytes(3, "big")))
    + ebml(b"\x16\x54\xae\x6b", ebml(b"\xae", ebml(b"\xd7", b"\x01") + ebml(b"\x83", b"\x01"))
           + ebml(b"\xae", ebml(b"\xd7", b"\x02") + ebml(b"\x83", b"\x02"))))


def webm_block(track, time, group=False):
    """Video is track 1 ("V"), audio track 2 ("A"); the payload names the block."""
    body = bytes([0x80 | track]) + time.to_bytes(2, "big", signed=True)
    payload = f"{'VA'[track - 1]}{time}".encode() * 3
    if group:
        return ebml(b"\xa0", ebml(b"\xa1", body + b"\x00" + payload) + ebml(b"\xfb", b"\x28"))
    return ebml(b"\xa3", body + b"\x80" + payload)


def webm_cluster(timecode, blocks, unknown=False):
    return ebml(CLUSTER, ebml(b"\xe7", timecode.to_bytes(2, "big")) + b"".join(blocks), unknown)


def webm_cases(folder):
    V, A = (lambda time, **kw: webm_block(1, time, **kw)), (lambda time, **kw: webm_block(2, time, **kw))
    # ffmpeg's VP8 + Opus layout: an audio block 1 ms ahead of a video block,
    # video at -1 ms after the first audio block, and a BlockGroup.
    ffmpeg = [webm_cluster(0, [A(0), V(0), A(21), A(41), V(40), A(61), A(81), V(80)]),
              webm_cluster(981, [A(0), V(-1), A(20), V(39)]),
              webm_cluster(1341, [A(0), V(-1, group=True), A(20)])]
    ordered = [webm_cluster(0, [A(0), V(0), A(21), V(40), A(41), A(61), V(80), A(81)]),
               webm_cluster(981, [V(-1), A(0), A(20), V(39)]),
               webm_cluster(1341, [V(-1, group=True), A(0), A(20)])]
    recorder = [webm_cluster(0, [V(0), A(5), V(33), A(25)], unknown=True), webm_cluster(66, [V(0), A(0)], unknown=True)]
    partial = webm_cluster(2000, [A(0), V(-1)])
    cases = {
        "ffmpeg-interleaving": ([WEBM_HEADER + b"".join(ffmpeg)], WEBM_HEADER + b"".join(ordered)),
        "already-ordered": ([WEBM_HEADER + b"".join(ordered)], WEBM_HEADER + b"".join(ordered)),
        # Each track keeps its own order (a reordered track is not "fixed").
        "per-track-order": ([WEBM_HEADER + webm_cluster(0, [V(0), V(80), A(10), V(40), A(50)])],
                            WEBM_HEADER + webm_cluster(0, [V(0), A(10), A(50), V(80), V(40)])),
        # MediaRecorder: unknown-size Clusters stream through untouched.
        "unknown-size-clusters": ([WEBM_HEADER + b"".join(recorder)], WEBM_HEADER + b"".join(recorder)),
        # A skipped gap drops the partial element; the next key Cluster follows cleanly.
        "gap-in-sized-cluster": ([WEBM_HEADER + ffmpeg[0] + partial[:len(partial) // 2], ffmpeg[1]],
                                 WEBM_HEADER + ordered[0] + ordered[1]),
        "gap-in-unknown-cluster": ([WEBM_HEADER + recorder[0] + V(66)[:9], ffmpeg[2]],
                                   WEBM_HEADER + recorder[0] + ordered[2]),
        "unparsable-passes-through": ([WEBM_HEADER + b"\x00junk" + ffmpeg[0]], WEBM_HEADER + b"\x00junk" + ffmpeg[0]),
    }
    entries = []
    for name, (parts, expected) in cases.items():
        files = []
        for index, part in enumerate(parts):
            (folder / f"{name}-{index}.webm").write_bytes(part)
            files.append(f"{name}-{index}.webm")
        (folder / f"{name}-expected.webm").write_bytes(expected)
        entries.append({"name": name, "parts": files, "expected": f"{name}-expected.webm"})
    return entries


class ZstdDecoderTest(unittest.TestCase):
    """ui/zstd.js decodes zstd frames exactly like libzstd and rejects the same invalid frames as
    ARCHON's Python reader. ARCHON_ZSTD_FULL=1 adds every level and the large frames (about 1 min)."""

    def test_node_suite_passes(self):
        node = node_executable()
        if node is None:
            self.skipTest("Node.js >= 20 is required for the zstd.js tests")
        if _zstd is None:
            self.skipTest("the zstd test vectors need compression.zstd or backports.zstd")
        quick = [] if os.environ.get("ARCHON_ZSTD_FULL") == "1" else ["--quick"]
        with tempfile.TemporaryDirectory() as folder:
            vectors = subprocess.run(
                [sys.executable, str(TESTS / "js" / "make_zstd_vectors.py"), *quick, folder],
                capture_output=True, text=True, timeout=600,
            )
            self.assertEqual(vectors.returncode, 0, vectors.stdout + vectors.stderr)
            result = subprocess.run([node, str(TESTS / "js" / "zstd_test.mjs"), folder],
                                    capture_output=True, text=True, timeout=600)
        output = f"node exit {result.returncode}\n{result.stdout}\n{result.stderr}"
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("all zstd tests passed", result.stdout, output)
        self.assertRegex(result.stdout, r"valid [1-9]\d*, invalid [1-9]\d*, corrupt [1-9]", output)


class LzmaDecoderTest(unittest.TestCase):
    """ui/lzma.js decodes boost-mode lzma blocks exactly like liblzma: it accepts precisely the
    payloads ARCHON's Python reader accepts, with the same output. ARCHON_LZMA_FULL=1 adds every
    preset, 8 MiB blocks and more random corruptions (about 2 min)."""

    def test_node_suite_passes(self):
        node = node_executable()
        if node is None:
            self.skipTest("Node.js >= 20 is required for the lzma.js tests")
        if not LZMA_AVAILABLE:
            self.skipTest("the lzma test vectors need a Python built with liblzma")
        quick = [] if os.environ.get("ARCHON_LZMA_FULL") == "1" else ["--quick"]
        with tempfile.TemporaryDirectory() as folder:
            vectors = subprocess.run(
                [sys.executable, str(TESTS / "js" / "make_lzma_vectors.py"), *quick, folder],
                capture_output=True, text=True, timeout=900,
            )
            self.assertEqual(vectors.returncode, 0, vectors.stdout + vectors.stderr)
            result = subprocess.run([node, str(TESTS / "js" / "lzma_test.mjs"), folder],
                                    capture_output=True, text=True, timeout=900)
        output = f"node exit {result.returncode}\n{result.stdout}\n{result.stderr}"
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("all lzma tests passed", result.stdout, output)
        self.assertRegex(result.stdout, r"valid [1-9]\d*, invalid [1-9]\d*, corrupt [1-9]", output)


class WebMOrderTest(unittest.TestCase):
    """ui/webm.js puts each Cluster's blocks in timecode order for Media Source Extensions."""

    def test_node_suite_passes(self):
        node = node_executable()
        if node is None:
            self.skipTest("Node.js >= 20 is required for the webm.js tests")
        if not (TESTS / "js" / "webm_order_test.mjs").is_file():
            self.skipTest("webm.js (live player) is not part of archon-core")
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            cases = webm_cases(folder)
            (folder / "webm-manifest.json").write_text(json.dumps({"cases": cases}), encoding="utf-8")
            result = subprocess.run([node, str(TESTS / "js" / "webm_order_test.mjs"), str(folder)],
                                    capture_output=True, text=True, timeout=120)
        output = f"node exit {result.returncode}\n{result.stdout}\n{result.stderr}"
        self.assertEqual(result.returncode, 0, output)
        self.assertIn(f"SUMMARY: {len(cases) * 4} checks, 0 failures", result.stdout, output)


if __name__ == "__main__":
    unittest.main()
