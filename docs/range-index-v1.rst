Optional ARCHON range index v1
==============================

Purpose and trust boundary
---------------------------

An ``.aidx`` sidecar accelerates repeated partial reads without altering the
ARCHON v2 archive. Building an index reads, verifies and decodes the entire
archive. Subsequent selected reads do not claim whole-archive integrity.
The sidecar is not authenticated: an attacker able to rewrite an archive and
its index can recompute their SHA-256 values. Use a separate trusted digest
or authenticated storage if sender authentication is required.

Do not modify archives concurrently with index creation or reading. Rebuild
the index whenever an archive is replaced. A size/header/footer mismatch
rejects an index; corruption in an unread block with unchanged header/footer
can remain undetected until a full validation.

Binary layout
--------------

All integers are unsigned little-endian, with no implicit alignment.
The fixed header uses ``<8sIQQQQ32s32s`` (108 bytes), in this order:

* Eight-byte magic ``ARXIDX00``.
* Four-byte index version, 1.
* Eight-byte total archive size.
* Eight-byte total archive header size (including JSON and header checksum).
* Eight-byte total original size.
* Eight-byte number of entries.
* SHA-256 of the complete original archive header.
* SHA-256 of the complete original archive footer (all 60 bytes).

Each entry uses ``<QQIIIB3x32s32s32s`` (128 bytes):

* Eight-byte original/decompressed offset.
* Eight-byte frame offset within the archive.
* Four-byte original block length.
* Four-byte encoded block length.
* Four-byte block metadata length.
* One-byte codec (0 raw, 1 zlib, 2 zstd or 3 lzma).
* Three reserved zero bytes.
* SHA-256 of the original 64-byte block frame.
* SHA-256 of the exact block metadata bytes.
* SHA-256 of the decoded block bytes.

Entries are in physical archive order, with contiguous decompressed offsets
and contiguous archive frame spans. Empty blocks can share the same original
offset. The last span ends exactly at the archive footer.

The sidecar ends in SHA-256 of its header and all entries, excluding this final
32-byte digest. Its exact length is ``108 + 128 * count + 32`` bytes. The current
implementation accepts at most 100,000 entries and a file of at most 32 MiB.
Other framing size limits are those of ARCHON v2.

Validation and costs
---------------------

Loading validates sidecar length/checksum/version, codec/reserved fields,
contiguous offsets, per-block bounds and totals before selected payload reads.
The archive size and actual header/footer must match the sidecar bindings.
Every selected frame and metadata section must match its indexed digest,
the encoded payload must match the original frame checksum, and bounded
decoding must match the indexed decoded-data digest.

The selected mode counts complete selected blocks against byte/block quotas,
even when only a small slice is returned. Exhausting the range iterator checks
all selected blocks. Full verification remains the default streaming mode and
counts all decoded blocks, including those outside the requested range.

Index creation is a full pass and additional storage, not a free optimization.
Loading currently reads and validates the whole capped index into Python
objects; memory and index-processing CPU are O(entries). Partial reads skip
unselected archive payloads but are not O(1) memory or logarithmic index lookup.
Measure index-building time, sidecar bytes and warm/cold repeated reads
separately from compression and full-archive validation.

In-memory reuse
---------------

``load_index(path)`` validates a sidecar once and ``build_memory_index(archive)``
performs the same full verifying pass without writing a sidecar. Both return an
immutable ``RangeIndex`` that ``stream_range`` accepts in place of a path and
that threads may share. Each read still re-checks the archive size and the
header/footer bindings, so a replaced archive raises ``Stale range index``.
``RangeIndex.etag`` is the hex SHA-256 of the archive footer, whose checksum
covers every preceding archive byte; ``archon serve`` uses it as a strong HTTP
``ETag`` for ``/media``.
