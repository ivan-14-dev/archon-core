/**
 * ARCHON v2 archive codec for browsers and Node.js >= 20.
 *
 * Dependency-free ES module (no build step, no eval: safe under a strict CSP)
 * implementing docs/format-v2.rst with the validation rules of
 * archon/format/container.py:
 *
 *   const data = response.body.pipeThrough(new ArchonDecompressionStream());
 *   const archive = await compress(bytes, { mode: "fast" });
 *
 * Decoded blocks are released one by one, once their payload SHA-256 and
 * zlib/zstd/lzma stream are verified. The whole archive (footer counts and sizes,
 * archive SHA-256, end of input) is verified only when the input ends without
 * error: consumers must not treat output as complete before that. SHA-256
 * detects corruption; it does not authenticate the sender.
 *
 * zstd blocks use the native DecompressionStream("zstd") when the runtime has
 * one, else the bundled decoder (zstd.js); lzma blocks (boost mode) use the
 * bundled LZMA2 decoder (lzma.js). Archives with the digest chain
 * header flag hash payloads once (their block checksum, with WebCrypto); the
 * archive checksum covers headers, block frames and footer.
 */

import { decompressLzma } from "./lzma.js";
import { ZstdError, decompressZstd, zstdFrameInfo } from "./zstd.js";

export const MEDIA_TYPE = "application/vnd.archon";
export const MAX_BLOCK_SIZE = 8 * 1024 * 1024;
export const MAX_ENCODED_SIZE = MAX_BLOCK_SIZE + 65536;
export const MAX_METADATA_SIZE = 1024 * 1024;
export const DEFAULT_BLOCK_SIZE = 1024 * 1024;
/** Size of the fixed block frame struct that precedes block metadata and payload. */
export const BLOCK_HEADER_SIZE = 64;
export const MODES = Object.freeze(["fast", "balanced", "ultra", "boost", "streaming"]);

const MAGIC = Uint8Array.of(0x41, 0x52, 0x43, 0x48, 0x4f, 0x4e, 0x00, 0x02);
const BLK2 = 0x324b4c42; // "BLK2" and "END2" read as little-endian u32
const END2 = 0x32444e45;
const HEADER_SIZE = 16;
const FOOTER_SIZE = 60;
/** Header flag: the archive checksum skips payloads (bound by their block checksums). */
export const FLAG_DIGEST_CHAIN = 0x0001;
const CODEC_NAMES = Object.freeze(["raw", "zlib", "zstd", "lzma"]);
const SLICE = 65536; // bounds zlib expansion per write while inflating
const MAX_INFLIGHT = 4;
const noop = () => {};

/** Error raised for invalid, corrupted or truncated ARCHON data. */
export class ArchonError extends Error {
  constructor(message, options) {
    super(message, options);
    this.name = "ArchonError";
  }
}

// Plain Uint8Array views (no copy), so that subclasses such as Node's Buffer
// (whose slice() does not copy) behave like web byte arrays.
function toBytes(chunk) {
  if (ArrayBuffer.isView(chunk)) {
    return chunk.constructor === Uint8Array ? chunk : new Uint8Array(chunk.buffer, chunk.byteOffset, chunk.byteLength);
  }
  if (chunk instanceof ArrayBuffer) return new Uint8Array(chunk);
  throw new TypeError("ARCHON expects Uint8Array, ArrayBuffer or ArrayBufferView data");
}

function concat(parts, length = parts.reduce((total, part) => total + part.length, 0)) {
  if (parts.length === 1 && parts[0].length === length) return parts[0];
  const result = new Uint8Array(length);
  let offset = 0;
  for (const part of parts) {
    result.set(part, offset);
    offset += part.length;
  }
  return result;
}

function equalBytes(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

const hex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
const dataView = (bytes) => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);

/** Unsigned 64-bit field: a Number when exactly representable, else a BigInt. */
function readU64(view, offset) {
  const low = view.getUint32(offset, true);
  const high = view.getUint32(offset + 4, true);
  return high < 0x200000 ? high * 0x100000000 + low : (BigInt(high) << 32n) | BigInt(low);
}

// ---------------------------------------------------------------- JSON metadata

const STRICT_UTF8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const UTF8 = new TextEncoder();
// Tokens of text already accepted by JSON.parse; literals contain no digit or quote.
const JSON_TOKEN = /"[^"\\]*(?:\\.[^"\\]*)*"|-?\d[\d.eE+-]*|[{}[\],]/g;

/** Parse metadata like Python's reader: UTF-8 JSON object, no duplicate keys or non-finite numbers. */
function parseMetadata(bytes) {
  let text, value;
  try {
    text = STRICT_UTF8.decode(bytes);
    value = JSON.parse(text);
  } catch (error) {
    throw new ArchonError("Invalid JSON metadata", { cause: error });
  }
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    throw new ArchonError("Metadata must be a JSON object");
  }
  if (text.length <= 2) return value;
  const stack = [];
  let keys = null;
  let expectKey = false;
  for (const [token] of text.matchAll(JSON_TOKEN)) {
    const first = token[0];
    if (first === '"') {
      if (!expectKey) continue;
      const key = JSON.parse(token);
      if (keys.has(key)) throw new ArchonError("Invalid JSON metadata: duplicate key");
      keys.add(key);
      expectKey = false;
    } else if (first === "{" || first === "[") {
      stack.push(keys);
      keys = first === "{" ? new Set() : null;
      expectKey = first === "{";
    } else if (first === "}" || first === "]") {
      keys = stack.pop();
      expectKey = false;
    } else if (first === ",") {
      expectKey = keys !== null;
    } else if (!Number.isFinite(Number(token))) {
      throw new ArchonError("Invalid JSON metadata: non-finite number");
    }
  }
  return value;
}

function compareCodePoints(a, b) {
  const x = Array.from(a);
  const y = Array.from(b);
  for (let i = 0; i < x.length && i < y.length; i++) {
    const diff = x[i].codePointAt(0) - y[i].codePointAt(0);
    if (diff) return diff;
  }
  return x.length - y.length;
}

/** Python json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False). */
function canonicalJson(value) {
  if (value !== null && typeof value === "object" && typeof value.toJSON === "function") value = value.toJSON();
  if (typeof value === "bigint") return value.toString();
  if (typeof value === "number" && !Number.isFinite(value)) throw new TypeError("Metadata numbers must be finite");
  if (Array.isArray(value)) {
    return `[${value.map((item) => (skipped(item) ? "null" : canonicalJson(item))).join(",")}]`;
  }
  if (value !== null && typeof value === "object") {
    const keys = Object.keys(value).filter((key) => !skipped(value[key])).sort(compareCodePoints);
    return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

const skipped = (value) => value === undefined || typeof value === "function" || typeof value === "symbol";

function metadataBytes(metadata) {
  if (metadata === null || typeof metadata !== "object" || Array.isArray(metadata)) {
    throw new TypeError("Metadata must be a JSON object");
  }
  const encoded = UTF8.encode(canonicalJson(metadata));
  if (encoded.length > MAX_METADATA_SIZE) throw new RangeError("Metadata exceeds 1 MiB");
  return encoded;
}

// ---------------------------------------------------------------------- SHA-256

const K = new Int32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

/** Compress the 64-byte block at p[pos] into state h (int32 arithmetic; w is scratch). */
function sha256Block(h, w, p, pos) {
  for (let i = 0; i < 16; i++, pos += 4) {
    w[i] = (p[pos] << 24) | (p[pos + 1] << 16) | (p[pos + 2] << 8) | p[pos + 3];
  }
  for (let i = 16; i < 64; i++) {
    const x = w[i - 15];
    const y = w[i - 2];
    const s0 = ((x >>> 7) | (x << 25)) ^ ((x >>> 18) | (x << 14)) ^ (x >>> 3);
    const s1 = ((y >>> 17) | (y << 15)) ^ ((y >>> 19) | (y << 13)) ^ (y >>> 10);
    w[i] = (((w[i - 16] + s0) | 0) + ((w[i - 7] + s1) | 0)) | 0;
  }
  let a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], hh = h[7];
  for (let i = 0; i < 64; i++) {
    const s1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
    const t1 = (((hh + s1) | 0) + ((((e & f) ^ (~e & g)) + ((K[i] + w[i]) | 0)) | 0)) | 0;
    const s0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
    const t2 = (s0 + ((a & b) ^ (a & c) ^ (b & c))) | 0;
    hh = g;
    g = f;
    f = e;
    e = (d + t1) | 0;
    d = c;
    c = b;
    b = a;
    a = (t1 + t2) | 0;
  }
  h[0] = (h[0] + a) | 0;
  h[1] = (h[1] + b) | 0;
  h[2] = (h[2] + c) | 0;
  h[3] = (h[3] + d) | 0;
  h[4] = (h[4] + e) | 0;
  h[5] = (h[5] + f) | 0;
  h[6] = (h[6] + g) | 0;
  h[7] = (h[7] + hh) | 0;
}

/** Incremental SHA-256 (WebCrypto has no streaming digest). */
export class Sha256 {
  #h = new Int32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  #w = new Int32Array(64);
  #block = new Uint8Array(64);
  #fill = 0;
  #length = 0;

  /** Add bytes; returns this. */
  update(data) {
    const bytes = toBytes(data);
    const n = bytes.length;
    let pos = 0;
    this.#length += n;
    if (this.#fill) {
      pos = Math.min(64 - this.#fill, n);
      this.#block.set(bytes.subarray(0, pos), this.#fill);
      this.#fill += pos;
      if (this.#fill < 64) return this;
      sha256Block(this.#h, this.#w, this.#block, 0);
      this.#fill = 0;
    }
    const end = n - ((n - pos) % 64);
    for (const h = this.#h, w = this.#w; pos < end; pos += 64) sha256Block(h, w, bytes, pos);
    if (end < n) {
      this.#block.set(bytes.subarray(end), 0);
      this.#fill = n - end;
    }
    return this;
  }

  /** Digest of the bytes so far (Uint8Array(32)); update() may continue afterwards. */
  digest() {
    const h = this.#h.slice();
    const tail = new Uint8Array(this.#fill < 56 ? 64 : 128);
    tail.set(this.#block.subarray(0, this.#fill));
    tail[this.#fill] = 0x80;
    const view = dataView(tail);
    view.setUint32(tail.length - 8, Math.floor(this.#length / 0x20000000));
    view.setUint32(tail.length - 4, (this.#length % 0x20000000) * 8);
    for (let pos = 0; pos < tail.length; pos += 64) sha256Block(h, this.#w, tail, pos);
    const out = new Uint8Array(32);
    const outView = dataView(out);
    for (let i = 0; i < 8; i++) outView.setInt32(i * 4, h[i]);
    return out;
  }
}

/** One-shot SHA-256 with WebCrypto (falls back to Sha256 outside secure contexts). */
export async function sha256(bytes) {
  bytes = toBytes(bytes);
  const subtle = globalThis.crypto?.subtle;
  if (subtle) return new Uint8Array(await subtle.digest("SHA-256", bytes));
  return new Sha256().update(bytes).digest();
}

// -------------------------------------------------------------------- zlib codec

async function pump(stream, data, limit = Infinity) {
  const writer = stream.writable.getWriter();
  const writing = (async () => {
    for (let i = 0; i < data.length; i += SLICE) await writer.write(data.subarray(i, i + SLICE));
    await writer.close();
  })();
  writing.catch(noop); // its errors also reach the reader
  const reader = stream.readable.getReader();
  const parts = [];
  let length = 0;
  try {
    for (let chunk; !(chunk = await reader.read()).done; ) {
      length += chunk.value.length;
      if (length > limit) throw new ArchonError("decoded data exceeds the declared size");
      parts.push(chunk.value);
    }
    await writing;
  } catch (error) {
    reader.cancel().catch(noop);
    throw error;
  }
  return concat(parts, length);
}

let junkRejected; // whether this runtime's DecompressionStream rejects data after the zlib stream

function adler32(bytes) {
  let a = 1, b = 0;
  for (let i = 0; i < bytes.length; ) {
    for (const end = Math.min(i + 5552, bytes.length); i < end; i++) {
      a += bytes[i];
      b += a;
    }
    a %= 65521;
    b %= 65521;
  }
  return (b * 65536 + a) >>> 0;
}

async function inflate(data, size) {
  junkRejected ??= pump(new DecompressionStream("deflate"), Uint8Array.of(0x78, 0x9c, 3, 0, 0, 0, 0, 1, 0))
    .then(() => false, () => true);
  let decoded;
  try {
    decoded = await pump(new DecompressionStream("deflate"), data, size);
  } catch (error) {
    const reason = error?.message || error?.cause?.message || error?.name || error;
    throw new ArchonError(`Invalid zlib block: ${reason}`, { cause: error });
  }
  if (decoded.length !== size) throw new ArchonError("Invalid zlib block: decoded size mismatch");
  // Fallback for runtimes ignoring trailing data: a complete stream ends with its Adler-32.
  if (!(await junkRejected) && adler32(decoded) !== dataView(data).getUint32(data.length - 4)) {
    throw new ArchonError("Invalid zlib block: trailing data after the zlib stream");
  }
  return decoded;
}

const deflate = (data) => pump(new CompressionStream("deflate"), data);

let nativeZstd; // whether this runtime has DecompressionStream("zstd")

/** Inflate one strict ARCHON zstd frame (single frame, content size = `size`, window <= 8 MiB). */
async function inflateZstd(data, size) {
  let decoded;
  try {
    const info = zstdFrameInfo(data); // structure, limits and no trailing data, before any work
    if (info.contentSize !== size) throw new ZstdError("frame content size mismatch");
    if (nativeZstd === undefined) {
      try {
        new DecompressionStream("zstd");
        nativeZstd = true;
      } catch {
        nativeZstd = false;
      }
    }
    decoded = nativeZstd ? await pump(new DecompressionStream("zstd"), data, size) : decompressZstd(data, size);
  } catch (error) {
    if (error instanceof ArchonError) throw error;
    const reason = error?.message || error?.cause?.message || error?.name || error;
    throw new ArchonError(`Invalid zstd block: ${reason}`, { cause: error });
  }
  if (decoded.length !== size) throw new ArchonError("Invalid zstd block: decoded size mismatch");
  return decoded;
}

async function inflateLzma(data, size) {
  try {
    return decompressLzma(data, size);
  } catch (error) {
    const reason = error?.message?.replace(/^Invalid lzma block: /, "") || error?.name || error;
    throw new ArchonError(`Invalid lzma block: ${reason}`, { cause: error });
  }
}

// ---------------------------------------------------------------------- decoder

function headerMetadataSize(prefix) {
  const view = dataView(prefix);
  if (!equalBytes(prefix.subarray(0, 8), MAGIC) || view.getUint16(8, true) !== 2) {
    throw new ArchonError("Unsupported ARCHON format/version; only v2 is supported");
  }
  if (view.getUint16(10, true) & ~FLAG_DIGEST_CHAIN) throw new ArchonError("Unsupported ARCHON v2 header flags");
  const size = view.getUint32(12, true);
  if (size > MAX_METADATA_SIZE) throw new ArchonError("Metadata exceeds 1 MiB");
  return size;
}

/** Validate a 64-byte BLK2 struct like container.py's _records_parser. */
function parseFrame(bytes) {
  const view = dataView(bytes);
  if (view.getUint32(0, true) !== BLK2) throw new ArchonError("Invalid ARCHON block marker");
  const codec = bytes[12];
  const originalSize = view.getUint32(20, true);
  const encodedSize = view.getUint32(24, true);
  const metadataSize = view.getUint32(28, true);
  if (bytes[13] | bytes[14] | bytes[15]) throw new ArchonError("Unsupported block flags");
  if (codec > 3) throw new ArchonError("Unsupported ARCHON wire codec");
  if (originalSize > MAX_BLOCK_SIZE) throw new ArchonError("Invalid original block size");
  if (encodedSize > MAX_ENCODED_SIZE) throw new ArchonError("Invalid encoded block size");
  if (codec === 0 && encodedSize !== originalSize) throw new ArchonError("Raw block size mismatch");
  if (codec === 1 && encodedSize < 8) throw new ArchonError("Zlib block is too short");
  if (codec === 2 && encodedSize < 9) throw new ArchonError("Zstd block is too short");
  if (codec === 3 && encodedSize < 2) throw new ArchonError("Lzma block is too short");
  if (metadataSize > MAX_METADATA_SIZE) throw new ArchonError("Block metadata exceeds 1 MiB");
  return {
    id: readU64(view, 4), codec, pipelineId: view.getUint32(16, true),
    originalSize, encodedSize, metadataSize, checksum: bytes.slice(32, 64),
  };
}

/** Check the payload SHA-256 (when `verify`), then decode it or copy it. */
async function decodePayload(frame, payload, verify) {
  const checking = verify ? sha256(payload) : null;
  checking?.catch(noop);
  if (frame.codec >= 2 && checking) {
    // The bundled zstd and lzma decoders run on this thread: check the payload first.
    if (!equalBytes(await checking, frame.checksum)) throw new ArchonError("ARCHON block checksum mismatch");
    return frame.codec === 2 ? inflateZstd(payload, frame.originalSize) : inflateLzma(payload, frame.originalSize);
  }
  const decoding = frame.codec === 1 ? inflate(payload, frame.originalSize)
    : frame.codec === 2 ? inflateZstd(payload, frame.originalSize)
      : frame.codec === 3 ? inflateLzma(payload, frame.originalSize) : null;
  decoding?.catch(noop); // reported after the checksum
  if (checking && !equalBytes(await checking, frame.checksum)) {
    throw new ArchonError("ARCHON block checksum mismatch");
  }
  return decoding ? decoding : new Uint8Array(payload);
}

const blockInfo = (frame, metadata) => ({
  id: frame.id, codec: CODEC_NAMES[frame.codec], originalSize: frame.originalSize,
  encodedSize: frame.encodedSize, metadata,
});

/**
 * Decode ONE block frame exactly as stored in an archive (64-byte struct,
 * block metadata, payload), e.g. fetched with an HTTP Range request.
 * Checks the payload SHA-256 unless `verify` is false.
 * @returns {Promise<{id: number|bigint, codec: string, originalSize: number,
 *   encodedSize: number, metadata: object, data: Uint8Array}>}
 */
export async function decodeFrame(bytes, { verify = true } = {}) {
  bytes = toBytes(bytes);
  if (bytes.length < BLOCK_HEADER_SIZE) throw new ArchonError("Truncated ARCHON block frame");
  const frame = parseFrame(bytes.subarray(0, BLOCK_HEADER_SIZE));
  const payloadStart = BLOCK_HEADER_SIZE + frame.metadataSize;
  if (bytes.length !== payloadStart + frame.encodedSize) {
    throw new ArchonError("ARCHON block frame length mismatch");
  }
  const metadata = parseMetadata(bytes.subarray(BLOCK_HEADER_SIZE, payloadStart));
  const data = await decodePayload(frame, bytes.subarray(payloadStart), verify);
  return { ...blockInfo(frame, metadata), data };
}

/**
 * Parse and verify the header at the start of `bytes`.
 * @returns {{metadata: object, size: number, flags: number}} metadata, header
 *   length in bytes and header flags (FLAG_DIGEST_CHAIN)
 */
export function parseHeader(bytes) {
  bytes = toBytes(bytes);
  const end = bytes.length >= HEADER_SIZE ? HEADER_SIZE + headerMetadataSize(bytes) : Infinity;
  if (bytes.length < end + 32) throw new ArchonError("Truncated ARCHON v2 header");
  if (!equalBytes(new Sha256().update(bytes.subarray(0, end)).digest(), bytes.subarray(end, end + 32))) {
    throw new ArchonError("ARCHON header checksum mismatch");
  }
  return {
    metadata: parseMetadata(bytes.subarray(HEADER_SIZE, end)), size: end + 32,
    flags: dataView(bytes).getUint16(10, true),
  };
}

/**
 * Push-style validating decoder with buffering bounded by one block frame.
 *
 * Options: `verify` ("full": archive SHA-256, cheap for digest chain archives,
 * or "blocks": skip it but check every block checksum, header checksum and
 * footer totals),
 * `maxOutputBytes`, and callbacks `onheader(metadata)`, `onblock(info)` with
 * info `{index, id, codec, originalSize, encodedSize, metadata, archiveOffset,
 * originalOffset}` (called before the block's data is released) and
 * `onend(summary)` once `end()` has verified the complete archive.
 * After any error the decoder is unusable.
 */
export class ArchonDecoder {
  #maxOutput;
  #callbacks;
  #digest;
  #step = "header";
  #need = HEADER_SIZE;
  #buffer = null;
  #fill = 0;
  #offset = 0;
  #recordOffset = 0;
  #header = [];
  #block = null;
  #chain = false;
  #queue = Promise.resolve();
  #error = null;

  constructor({ verify = "full", maxOutputBytes = Infinity, onheader, onblock, onend } = {}) {
    if (verify !== "full" && verify !== "blocks") throw new TypeError('verify must be "full" or "blocks"');
    if (!(maxOutputBytes >= 0)) throw new TypeError("maxOutputBytes must be a non-negative number");
    this.#maxOutput = maxOutputBytes;
    this.#callbacks = { onheader, onblock, onend };
    this.#digest = verify === "full" ? new Sha256() : null;
    /** Header metadata, once verified. */
    this.metadata = null;
    /** `{originalSize, compressedSize, blockCount, checksum}` once the archive is complete. */
    this.summary = null;
    /** True once a valid footer was read. */
    this.eof = false;
    this.inputBytes = 0;
    this.outputBytes = 0;
    this.blocks = 0;
  }

  /**
   * Feed archive bytes in any chunking. Resolves to the newly verified,
   * non-empty blocks, or calls `emit(block)` for each one as soon as it is
   * verified when given. Calls are processed in order.
   * @returns {Promise<Uint8Array[]>}
   */
  push(chunk, emit) {
    let input;
    try {
      input = toBytes(chunk);
    } catch (error) {
      return Promise.reject(error);
    }
    return this.#serial(async () => {
      const output = [];
      await this.#feed(input, emit ?? ((block) => output.push(block)));
      return output;
    });
  }

  /** Signal end of input; resolves to the summary, rejects if the archive is incomplete. */
  end() {
    return this.#serial(async () => {
      if (!this.eof) throw new ArchonError("Truncated ARCHON v2 archive");
      if (this.#callbacks.onend) {
        const { onend } = this.#callbacks;
        this.#callbacks.onend = null;
        onend(this.summary);
      }
      return this.summary;
    });
  }

  #serial(task) {
    const run = this.#queue.then(async () => {
      if (this.#error) throw new ArchonError(`ARCHON decoder failed earlier: ${this.#error.message}`);
      try {
        return await task();
      } catch (error) {
        this.#error = error;
        throw error;
      }
    });
    this.#queue = run.then(noop, noop);
    return run;
  }

  async #feed(input, emit) {
    this.inputBytes += input.length;
    let pos = 0;
    while (!this.eof) {
      const need = this.#need;
      let bytes;
      if (this.#fill === 0 && input.length - pos >= need) {
        bytes = input.subarray(pos, pos + need);
        pos += need;
      } else if (pos === input.length) {
        return;
      } else {
        this.#buffer ??= new Uint8Array(need);
        const n = Math.min(need - this.#fill, input.length - pos);
        this.#buffer.set(input.subarray(pos, pos + n), this.#fill);
        this.#fill += n;
        pos += n;
        if (this.#fill < need) return;
        bytes = this.#buffer;
        this.#buffer = null;
        this.#fill = 0;
      }
      this.#offset += bytes.length;
      const decoded = await this.#advance(bytes);
      if (decoded?.length) emit(decoded);
    }
    if (pos < input.length) throw new ArchonError("Trailing bytes after ARCHON footer");
  }

  #expect(step, need) {
    this.#step = step;
    this.#need = need;
  }

  async #advance(bytes) {
    const step = this.#step;
    if (step !== "data" && step !== "footer-checksum") this.#digest?.update(bytes);
    switch (step) {
      case "header": {
        this.#header.push(new Uint8Array(bytes));
        const size = headerMetadataSize(bytes);
        this.#chain = (dataView(bytes).getUint16(10, true) & FLAG_DIGEST_CHAIN) !== 0;
        return this.#expect("header-metadata", size);
      }
      case "header-metadata":
        this.#header.push(new Uint8Array(bytes));
        return this.#expect("header-checksum", 32);
      case "header-checksum": {
        if (!equalBytes(await sha256(concat(this.#header)), bytes)) {
          throw new ArchonError("ARCHON header checksum mismatch");
        }
        this.metadata = parseMetadata(this.#header[1]);
        this.#header = null;
        this.#callbacks.onheader?.(this.metadata);
        return this.#expect("marker", 4);
      }
      case "marker": {
        this.#recordOffset = this.#offset - 4;
        const marker = dataView(bytes).getUint32(0, true);
        if (marker === BLK2) return this.#expect("frame", BLOCK_HEADER_SIZE - 4);
        if (marker === END2) return this.#expect("footer", 24);
        throw new ArchonError("Invalid ARCHON block marker");
      }
      case "frame": {
        const struct = new Uint8Array(BLOCK_HEADER_SIZE);
        dataView(struct).setUint32(0, BLK2, true);
        struct.set(bytes, 4);
        const frame = parseFrame(struct);
        if (this.outputBytes + frame.originalSize > this.#maxOutput) {
          throw new ArchonError(`ARCHON output exceeds maxOutputBytes (${this.#maxOutput})`);
        }
        this.#block = { ...frame, offset: this.#recordOffset };
        return this.#expect("block-metadata", frame.metadataSize);
      }
      case "block-metadata":
        this.#block.metadata = parseMetadata(bytes);
        return this.#expect("data", this.#block.encodedSize);
      case "data":
        return this.#data(bytes);
      case "footer": {
        const view = dataView(bytes);
        if (readU64(view, 0) !== this.blocks) throw new ArchonError("ARCHON footer block count mismatch");
        if (readU64(view, 8) !== this.outputBytes) throw new ArchonError("ARCHON footer original size mismatch");
        if (readU64(view, 16) !== this.#recordOffset + FOOTER_SIZE) {
          throw new ArchonError("ARCHON footer archive size mismatch");
        }
        return this.#expect("footer-checksum", 32);
      }
      case "footer-checksum":
        if (this.#digest && !equalBytes(this.#digest.digest(), bytes)) {
          throw new ArchonError("ARCHON archive checksum mismatch");
        }
        this.summary = {
          originalSize: this.outputBytes,
          compressedSize: this.#offset,
          blockCount: this.blocks,
          checksum: hex(bytes),
        };
        this.eof = true;
        return null;
    }
  }

  async #data(bytes) {
    const block = this.#block;
    const decoding = decodePayload(block, bytes, true);
    decoding.catch(noop);
    if (!this.#chain) this.#digest?.update(bytes); // overlaps with the native hashing and inflating
    const data = await decoding;
    const info = {
      index: this.blocks, ...blockInfo(block, block.metadata),
      archiveOffset: block.offset, originalOffset: this.outputBytes,
    };
    this.blocks += 1;
    this.outputBytes += data.length;
    this.#block = null;
    this.#expect("marker", 4);
    this.#callbacks.onblock?.(info);
    return data;
  }
}

/**
 * TransformStream decoding archive bytes into verified blocks (one Uint8Array
 * per non-empty block), e.g. `response.body.pipeThrough(new ArchonDecompressionStream())`.
 * Takes the ArchonDecoder options; errors on invalid, corrupted or truncated input.
 */
export class ArchonDecompressionStream extends TransformStream {
  #decoder;

  constructor(options = {}) {
    const decoder = new ArchonDecoder(options);
    super({
      transform: (chunk, controller) => decoder.push(chunk, (block) => controller.enqueue(block)).then(noop),
      flush: () => decoder.end().then(noop),
    });
    this.#decoder = decoder;
  }

  get decoder() { return this.#decoder; }
  get metadata() { return this.#decoder.metadata; }
  get summary() { return this.#decoder.summary; }
  get inputBytes() { return this.#decoder.inputBytes; }
  get outputBytes() { return this.#decoder.outputBytes; }
  get blocks() { return this.#decoder.blocks; }
}

// ---------------------------------------------------------------------- encoder

function checkBlockId(id) {
  const valid = typeof id === "bigint" ? id >= 0n && id < 1n << 64n : Number.isSafeInteger(id) && id >= 0;
  if (!valid) throw new RangeError("Block id must be an integer between 0 and 2**64 - 1");
  return BigInt(id);
}

/**
 * Low-level archive writer: `header()`, then `await block(data)` per block,
 * then `footer()`. Concurrent block() calls are encoded in parallel and
 * committed in call order; await them all before footer(). Header metadata is
 * `{block_size, codec: "zlib", mode, ...metadata}` as canonical JSON.
 * CompressionStream has no level setting: `mode` is recorded, not applied.
 * `chain` (default true) sets the digest chain header flag: the archive
 * checksum then skips payloads, already bound by their block checksums
 * (readers before ARCHON 2.2 reject such archives; pass false for them).
 */
export class ArchonEncoder {
  #header;
  #digest = new Sha256();
  #chain;
  #state = "header";
  #calls = 0;
  #pending = 0;
  #tail = Promise.resolve();

  constructor({ mode = "balanced", blockSize = DEFAULT_BLOCK_SIZE, metadata = {}, chain = true } = {}) {
    if (!MODES.includes(mode)) throw new TypeError(`Unknown ARCHON mode: ${mode}`);
    if (!Number.isInteger(blockSize) || blockSize < 1 || blockSize > MAX_BLOCK_SIZE) {
      throw new RangeError("blockSize must be between 1 and 8 MiB");
    }
    if (metadata === null || typeof metadata !== "object") throw new TypeError("metadata must be an object");
    this.mode = mode;
    this.blockSize = blockSize;
    this.metadata = { block_size: blockSize, codec: "zlib", mode, ...metadata };
    this.#chain = Boolean(chain);
    const encoded = metadataBytes(this.metadata);
    const header = new Uint8Array(HEADER_SIZE + encoded.length + 32);
    const view = dataView(header);
    header.set(MAGIC);
    view.setUint16(8, 2, true);
    view.setUint16(10, this.#chain ? FLAG_DIGEST_CHAIN : 0, true);
    view.setUint32(12, encoded.length, true);
    header.set(encoded, HEADER_SIZE);
    header.set(new Sha256().update(header.subarray(0, HEADER_SIZE + encoded.length)).digest(), header.length - 32);
    this.#header = header;
    this.inputBytes = 0;
    this.outputBytes = 0;
    this.blocks = 0;
    this.originalSize = 0;
    /** Hex SHA-256 of the whole archive, set by footer(). */
    this.checksum = null;
  }

  /** @returns {Uint8Array} the archive header; call once, first. */
  header() {
    if (this.#state !== "header") throw new ArchonError("ARCHON header already written");
    this.#state = "blocks";
    this.#digest.update(this.#header);
    this.outputBytes += this.#header.length;
    return this.#header;
  }

  /**
   * Encode one block (at most 8 MiB): zlib, or raw when deflate does not
   * shrink it. `data` must not change until the promise settles.
   * @param {Uint8Array} data
   * @param {{id?: number|bigint, metadata?: object}} [options] id defaults to the call index
   * @returns {Promise<Uint8Array>} the complete block frame
   */
  async block(data, { id, metadata = {} } = {}) {
    if (this.#state !== "blocks") throw new ArchonError("ARCHON blocks must follow the header and precede the footer");
    const bytes = toBytes(data);
    if (bytes.length > MAX_BLOCK_SIZE) throw new RangeError("Block exceeds 8 MiB");
    const blockId = checkBlockId(id ?? this.#calls);
    const encodedMetadata = metadataBytes(metadata);
    this.#calls += 1;
    this.#pending += 1;
    const encoding = (async () => {
      const deflated = bytes.length ? await deflate(bytes) : null;
      const zlib = deflated !== null && deflated.length < bytes.length;
      const payload = zlib ? deflated : bytes;
      const frame = new Uint8Array(BLOCK_HEADER_SIZE + encodedMetadata.length + payload.length);
      const view = dataView(frame);
      view.setUint32(0, BLK2, true);
      view.setBigUint64(4, blockId, true);
      frame[12] = zlib ? 1 : 0;
      view.setUint32(20, bytes.length, true);
      view.setUint32(24, payload.length, true);
      view.setUint32(28, encodedMetadata.length, true);
      frame.set(await sha256(payload), 32);
      frame.set(encodedMetadata, BLOCK_HEADER_SIZE);
      frame.set(payload, BLOCK_HEADER_SIZE + encodedMetadata.length);
      return frame;
    })();
    const committed = Promise.all([encoding, this.#tail]).then(([frame]) => {
      if (this.#state !== "blocks") throw new ArchonError("ARCHON encoder failed or finished earlier");
      this.#digest.update(this.#chain ? frame.subarray(0, BLOCK_HEADER_SIZE + encodedMetadata.length) : frame);
      this.inputBytes += bytes.length;
      this.originalSize += bytes.length;
      this.outputBytes += frame.length;
      this.blocks += 1;
      return frame;
    });
    this.#tail = committed.then(noop, () => { this.#state = "failed"; });
    try {
      return await committed;
    } finally {
      this.#pending -= 1;
    }
  }

  /** @returns {Uint8Array} the 60-byte footer; ends the archive. */
  footer() {
    if (this.#state !== "blocks") throw new ArchonError("ARCHON footer must follow the header, exactly once");
    if (this.#pending) throw new ArchonError("Await every ArchonEncoder.block() call before footer()");
    const footer = new Uint8Array(FOOTER_SIZE);
    const view = dataView(footer);
    view.setUint32(0, END2, true);
    view.setBigUint64(4, BigInt(this.blocks), true);
    view.setBigUint64(12, BigInt(this.originalSize), true);
    view.setBigUint64(20, BigInt(this.outputBytes + FOOTER_SIZE), true);
    const checksum = this.#digest.update(footer.subarray(0, 28)).digest();
    footer.set(checksum, 28);
    this.outputBytes += FOOTER_SIZE;
    this.checksum = hex(checksum);
    this.#state = "done";
    return footer;
  }
}

/**
 * TransformStream compressing raw bytes into an ARCHON archive: header first
 * (even for empty input), one block per `blockSize` input bytes (the last one
 * may be shorter), footer on close. Options: `{mode, blockSize, metadata}`.
 */
export class ArchonCompressionStream extends TransformStream {
  #encoder;

  constructor(options = {}) {
    const encoder = new ArchonEncoder(options);
    const size = encoder.blockSize;
    const inflight = [];
    let pending = null;
    let fill = 0;
    const drain = async (controller, keep) => {
      while (inflight.length > keep) controller.enqueue(await inflight.shift());
    };
    const submit = async (controller, data) => {
      const frame = encoder.block(data);
      frame.catch(noop);
      inflight.push(frame);
      await drain(controller, MAX_INFLIGHT - 1);
    };
    super({
      start: (controller) => controller.enqueue(encoder.header()),
      transform: async (chunk, controller) => {
        const input = toBytes(chunk);
        for (let pos = 0; pos < input.length; ) {
          if (fill === 0 && input.length - pos >= size) {
            await submit(controller, input.subarray(pos, pos + size));
            pos += size;
            continue;
          }
          pending ??= new Uint8Array(size);
          const n = Math.min(size - fill, input.length - pos);
          pending.set(input.subarray(pos, pos + n), fill);
          fill += n;
          pos += n;
          if (fill === size) {
            await submit(controller, pending);
            pending = null;
            fill = 0;
          }
        }
        await drain(controller, 0);
      },
      flush: async (controller) => {
        if (fill) await submit(controller, pending.subarray(0, fill));
        await drain(controller, 0);
        controller.enqueue(encoder.footer());
      },
    });
    this.#encoder = encoder;
  }

  get encoder() { return this.#encoder; }
  get metadata() { return this.#encoder.metadata; }
  get inputBytes() { return this.#encoder.inputBytes; }
  get outputBytes() { return this.#encoder.outputBytes; }
  get blocks() { return this.#encoder.blocks; }
}

// ---------------------------------------------------------------------- helpers

/** Decode and fully verify a complete archive. @returns {Promise<Uint8Array>} */
export async function decompress(bytes, options) {
  const decoder = new ArchonDecoder(options);
  const parts = await decoder.push(bytes);
  await decoder.end();
  return concat(parts);
}

/** Compress bytes into a complete archive. Options: `{mode, blockSize, metadata}`. */
export async function compress(bytes, options) {
  const stream = new ArchonCompressionStream(options);
  const writer = stream.writable.getWriter();
  const reader = stream.readable.getReader();
  const reading = (async () => {
    const parts = [];
    for (let chunk; !(chunk = await reader.read()).done; ) parts.push(chunk.value);
    return concat(parts);
  })();
  const [archive] = await Promise.all([reading, writer.write(toBytes(bytes)).then(() => writer.close())]);
  return archive;
}

/**
 * Decode a fetch() Response body: `decompressResponse(await fetch(url))`.
 * @returns {ReadableStream<Uint8Array>} verified blocks
 */
export function decompressResponse(response, options) {
  if (!response.ok) {
    throw new ArchonError(`Cannot decode ARCHON response from ${response.url || "server"}: HTTP ${response.status} ${response.statusText}`.trim());
  }
  if (!response.body) throw new ArchonError("ARCHON response has no body");
  return response.body.pipeThrough(new ArchonDecompressionStream(options));
}
