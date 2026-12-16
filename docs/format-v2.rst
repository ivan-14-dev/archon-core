ARCHON v2 wire specification
============================

Status and conventions
----------------------

This document specifies the existing stable v2 archive format. Adding the
optional range index does not change these bytes. All integers are unsigned,
little-endian and tightly packed, except explicitly reserved bytes. ``MiB``
means 1,048,576 bytes. SHA-256 values are 32 raw bytes, not hex strings.

An archive is exactly one header, zero or more blocks, and one footer. No
padding or trailing data is permitted. Version 1 and unknown versions, flags,
markers and codecs must be rejected, never heuristically recovered.

Main header
-----------

The fixed prefix uses ``<8sHHI`` (16 bytes):

========== ===== ==============================================
Offset     Bytes Field
========== ===== ==============================================
0          8     Magic: ``41 52 43 48 4f 4e 00 02``
8          2     Version: 2
10         2     Flags: 0, or 1 (bit 0, ``DIGEST_CHAIN``)
12         4     Metadata byte length, at most 1 MiB
========== ===== ==============================================

``DIGEST_CHAIN`` changes only what the footer digest covers (see Footer):
each payload is then hashed once, by its block checksum, instead of twice.
Other flag bits are reserved and must be rejected.

The prefix is followed by the declared UTF-8 JSON metadata bytes and then
SHA-256 of the prefix plus those exact metadata bytes. The total header size
is 48 plus the metadata length; the digest is not part of the metadata.

Metadata must decode to a JSON object. Duplicate keys, non-finite numbers,
invalid UTF-8 and malformed JSON are rejected. Writers use compact JSON;
readers must accept other valid JSON spellings within the wire byte limit.
Object key order and whitespace are not significant for the decoded object,
but are significant for the wire checksum. No metadata key overrides framing
sizes, codecs, counts or integrity checks.

Blocks
-------

The fixed block frame uses ``<4sQB3xIIII32s`` (64 bytes):

========== ===== ==============================================
Offset     Bytes Field
========== ===== ==============================================
0          4     Marker: ASCII ``BLK2``
4          8     Block identifier
12         1     Codec: 0 raw, 1 zlib, 2 zstd, 3 lzma
13         3     Reserved: all zero
16         4     Pipeline identifier (informational)
20         4     Original block length, at most 8 MiB
24         4     Encoded block length, at most 8 MiB + 64 KiB
28         4     Block metadata length, at most 1 MiB
32         32    SHA-256 of the encoded payload only
========== ===== ==============================================

Next come the declared block metadata bytes (same JSON rules as above), then
exactly the declared encoded payload bytes. Decode and concatenate blocks in
physical wire order, not sorted by identifier. Identifiers are unsigned
64-bit values and need not be consecutive.

For raw blocks, encoded and original lengths must match, including zero.
For zlib blocks, the payload is one complete zlib-wrapped DEFLATE stream (not
gzip or raw DEFLATE), at least 8 bytes long. The decoded length must equal the
declared original length. Readers must bound expansion before allocating the
output and reject incomplete streams, unused tails and concatenated streams.
The zlib stream itself carries its decoding parameters; metadata does not
select another decoder. Empty zlib blocks are permitted.

For zstd blocks (RFC 8878), the payload is exactly one zstd frame, at least
9 bytes long, with no trailing bytes, no skippable frames and no further
frames. Its frame header must declare the content size, equal to the
original length; the dictionary ID and content checksum flags and the
reserved bit must be clear (the block SHA-256 already covers the payload).
The window size must not exceed 8 MiB and the decoded length must equal the
original length, so a reader can bound memory before decoding. Every block
must respect RFC 8878 block limits (no reserved block type, a block size of at
most the smaller of the window and 128 KiB, compressed blocks of at least 2
bytes, raw and RLE blocks never regenerating more than the content size) and
every bitstream must be consumed exactly. Readers must reject anything else
instead of tolerating it.

For lzma blocks, the payload is a filter byte, then a raw LZMA2 stream as
written by liblzma's ``FORMAT_RAW`` (no ``.xz`` or ``.lzma`` container), at
least 2 bytes in all:

========== ===================================================================
Filter     Meaning
========== ===================================================================
0          No filter.
1          x86 branch converter (``FILTER_X86`` of XZ Utils, start offset 0),
           applied after LZMA2 decoding.
2          Delta (``FILTER_DELTA``); the next byte is the distance minus one
           (1 to 256), applied after LZMA2 decoding.
========== ===================================================================

Other filter bytes are invalid. Readers decode LZMA2 with an 8 MiB
dictionary: the first chunk must reset the dictionary and the first LZMA
chunk must set properties (``lc + lp`` at most 4); every LZMA chunk must
decode exactly its declared sizes and leave its range decoder finished; the
stream must end with its end-of-stream byte and no trailing bytes, and the
decoded length must equal the original length. Writers keep the encoder
dictionary at or below 8 MiB, so a match never reaches outside its block.

Every encoded payload checksum is checked before its data is accepted. The
frame and metadata are covered by the final archive checksum, not by the
payload checksum alone.

Footer
-------

The fixed footer prefix uses ``<4sQQQ`` (28 bytes):

========== ===== ==============================================
Offset     Bytes Field
========== ===== ==============================================
0          4     Marker: ASCII ``END2``
4          8     Number of physical block frames
12         8     Sum of all original block lengths
20         8     Entire archive size, including this footer
========== ===== ==============================================

The prefix is followed by SHA-256 of every preceding archive byte, including
this 28-byte footer prefix but excluding this last digest. With the
``DIGEST_CHAIN`` header flag, the encoded payload bytes are left out of this
digest (header, block frames, block metadata and the footer prefix remain);
each payload is bound to it through the SHA-256 in its block frame. The
footer is therefore 60 bytes long. All three totals must match the parsed archive.
A reader must reach EOF immediately afterward.

Integrity, streaming and resource policies
-------------------------------------------

SHA-256 provides corruption detection, not sender authentication, encryption,
or protection against someone who can rewrite data and checksums together.
Full archive validation requires consuming every block and the footer. A
streaming consumer can receive a valid prefix before a later error; only
successful iterator exhaustion confirms complete integrity.

Applications writing files should stage output and replace their destination
only after full validation. Applications should additionally enforce their
own cumulative output, block-count and cooperative time quotas. Individual
block bounds do not limit total archive size, processing time or disk usage.

Live profile
------------

A live stream (``archon.live``, ``/v1/live``) is an ordinary v2 archive
written while the data is produced: the header first, then each block as soon
as it is cut, the footer when the stream ends. It adds no wire change, only
conventions that any v2 reader can ignore:

* Header metadata contains a ``live`` object, e.g. ``{"channel", "media_type",
  "segment", "start", "heartbeat_ms", "server_time"}`` for a viewer stream.
* Block identifiers are the channel sequence numbers: absolute and increasing
  by one per published block, so a gap means blocks were skipped (a slow
  viewer jumped to a key point) and a viewer can resume at an exact id.
* Block metadata: ``time`` (publication time, milliseconds since the Unix
  epoch), ``key: true`` (a decoder may start at this block: for video, its
  first video frame is a keyframe),
  ``init: true`` (initialisation segment, e.g. WebM header or MP4
  ``ftyp``+``moov``, replayed before the first key block for late viewers).
* Empty raw blocks are markers that add no data: ``{"heartbeat": true}``
  (keep-alive while idle; its identifier is the next block id to expect)
  and, last before the footer, ``{"end": reason}``.

A stream cut before its footer is a truncated archive: everything received was
verified block by block, but readers must report it as incomplete. Block
sizes are free within the limits above, so a publisher can favour latency
(small blocks cut after a delay) or ratio (large blocks).

Reference vectors
------------------

``archon/tests/fixtures/v2-*.hex`` are frozen hexadecimal encodings of complete
archives, generated from the specification independently of the production
writer. Decode hex before passing them to an archive reader:

* ``v2-empty.hex``: 110 bytes, zero blocks, empty original.
* ``v2-raw.hex``: 188 bytes, one raw block, original
  ``41 52 43 48 4f 4e 20 76 32 0a 00 ff``.
* ``v2-mixed.hex``: 275 bytes, one zlib block containing ``hello `` repeated
  16 times followed by a raw block containing byte values 0 through 15.

The expected complete-archive SHA-256 values and originals are frozen in
``archon/tests/test_format_references.py``. Tests validate the reference reader,
production reader, writer reserialization and checksums. Do not regenerate
the fixtures merely to accommodate an implementation change.

Compression output can differ between zlib or zstd versions while remaining
valid v2. Codec changes require new explicit codec identifiers and
compatibility tests; existing identifiers must never silently change meaning.

Compatibility
-------------

Codec 2 (zstd) and the ``DIGEST_CHAIN`` flag were added in ARCHON 2.2, and
codec 3 (lzma, written by the ``boost`` mode) in ARCHON 2.3; 2.2 readers
reject lzma blocks with an "unsupported wire codec" error. Every 2.2 reader
reads all older archives. Since 2.2, writers default to zstd
(zlib when no zstd library is available; ``codec="zlib"`` forces it) and
set ``DIGEST_CHAIN``; ARCHON 2.1 and older readers reject such archives with
an "unsupported header flags" or "unsupported wire codec" error instead of
misreading them.
