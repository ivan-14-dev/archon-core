// Cross-language tests of archon/web/static/archon.js, driven by archon/tests/test_js.py.
//
//   node archon_js_test.mjs FOLDER
//
// FOLDER holds manifest.json and the Python-written archives it lists. The
// script decodes each one in several chunkings and verification modes, checks
// Sha256, ArchonEncoder and ArchonCompressionStream, and writes js-*.archon
// archives plus js-manifest.json for Python to decode. Exit status 0 = pass.

import { createHash, randomBytes } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { isDeepStrictEqual } from "node:util";
import zlib from "node:zlib";
import * as archon from "../../web/static/archon.js";

const folder = process.argv[2];
if (!folder) {
  console.error("usage: node archon_js_test.mjs FOLDER");
  process.exit(2);
}

const failures = [];
let checks = 0;
function check(condition, message) {
  checks += 1;
  if (!condition) {
    failures.push(message);
    console.error(`FAIL ${message}`);
  }
}

const sha = (bytes) => createHash("sha256").update(bytes).digest("hex");
const hex = (bytes) => Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength).toString("hex");
const concat = (parts) => new Uint8Array(Buffer.concat(parts));
const MiB = 1024 * 1024;

function random(seed) { // mulberry32
  return () => {
    seed = (seed + 0x6d2b79f5) | 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const CHUNK_LIMITS = { small: 97, random: 65536 };
function* chunked(bytes, chunking, seed = 1) {
  if (chunking === "whole") {
    yield bytes;
    return;
  }
  const next = random(seed + bytes.length);
  for (let pos = 0; pos < bytes.length; ) {
    const size = chunking === "bytes" ? 1 : 1 + Math.floor(next() * CHUNK_LIMITS[chunking]);
    yield bytes.subarray(pos, pos + size);
    pos += size;
  }
}

const sourceOf = (chunks) => new ReadableStream({
  pull(controller) {
    const next = chunks.next();
    if (next.done) controller.close();
    else controller.enqueue(next.value);
  },
}, { highWaterMark: 0 });

async function readAll(readable) {
  const parts = [];
  const reader = readable.getReader();
  for (let chunk; !(chunk = await reader.read()).done; ) parts.push(chunk.value);
  return parts;
}

async function expectError(promise, substring, label) {
  try {
    await promise;
    check(false, `${label}: expected an error containing "${substring}"`);
  } catch (error) {
    check(error instanceof Error && String(error.message).includes(substring),
      `${label}: expected an error containing "${substring}", got ${error?.stack ?? error}`);
  }
}

const startClock = () => ({ wall: performance.now(), cpu: process.cpuUsage() });
function measure(bytes, start) {
  const wall = (performance.now() - start.wall) / 1000;
  const cpu = process.cpuUsage(start.cpu);
  const mb = bytes / 1e6;
  return `${(mb / wall).toFixed(1)} MB/s (per CPU second: ${(mb / ((cpu.user + cpu.system) / 1e6)).toFixed(1)} MB/s)`;
}

// ------------------------------------------------------------------ decoding

async function streamDecode(bytes, chunking, options) {
  const events = { headers: [], blocks: [], ends: [], misordered: false };
  const stream = new archon.ArchonDecompressionStream({
    ...options,
    onheader: (metadata) => events.headers.push(metadata),
    onblock: (info) => events.blocks.push(info),
    onend: (summary) => events.ends.push(summary),
  });
  const reader = sourceOf(chunked(bytes, chunking)).pipeThrough(stream).getReader();
  const parts = [];
  for (let chunk; !(chunk = await reader.read()).done; ) {
    const reported = events.blocks.filter((info) => info.originalSize > 0).length;
    if (reported <= parts.length) events.misordered = true;
    parts.push(chunk.value);
  }
  return { data: concat(parts), parts, events, stream };
}

function checkDecoded(fixture, archive, { data, parts, events, stream }, label) {
  check(data.length === fixture.size && sha(data) === fixture.sha256, `${label}: decoded data`);
  check(events.headers.length === 1 && stream.metadata === events.headers[0], `${label}: onheader once`);
  if (fixture.header_metadata) {
    check(isDeepStrictEqual(events.headers[0], fixture.header_metadata), `${label}: header metadata`);
  }
  const summary = stream.summary;
  check(events.ends.length === 1 && events.ends[0] === summary, `${label}: onend once`);
  check(summary?.originalSize === fixture.size && summary.compressedSize === archive.length
    && summary.checksum === hex(archive.subarray(-32)), `${label}: summary ${JSON.stringify(summary)}`);
  check(stream.inputBytes === archive.length && stream.outputBytes === fixture.size, `${label}: byte counters`);
  check(stream.blocks === events.blocks.length, `${label}: block counter`);
  if (fixture.blocks != null) {
    check(summary?.blockCount === fixture.blocks && stream.blocks === fixture.blocks, `${label}: block count`);
  }
  check(!events.misordered, `${label}: onblock precedes each block's data`);
  check(parts.every((part) => part.length > 0)
    && parts.length === events.blocks.filter((info) => info.originalSize > 0).length,
  `${label}: one chunk per non-empty block`);
  const view = new DataView(archive.buffer, archive.byteOffset, archive.byteLength);
  let originalOffset = 0;
  events.blocks.forEach((info, index) => {
    const at = info.archiveOffset;
    check(info.index === index && info.originalOffset === originalOffset
      && view.getUint32(at, true) === 0x324b4c42 && view.getBigUint64(at + 4, true) === BigInt(info.id)
      && view.getUint32(at + 20, true) === info.originalSize && view.getUint32(at + 24, true) === info.encodedSize,
    `${label}: block info ${index}`);
    const big = BigInt(info.id) > BigInt(Number.MAX_SAFE_INTEGER);
    check(typeof info.id === (big ? "bigint" : "number"), `${label}: block id type`);
    originalOffset += info.originalSize;
  });
  if (fixture.block_ids) {
    check(isDeepStrictEqual(events.blocks.map((info) => String(info.id)), fixture.block_ids), `${label}: block ids`);
  }
  if (fixture.block_metadata) {
    check(isDeepStrictEqual(events.blocks.map((info) => info.metadata), fixture.block_metadata),
      `${label}: block metadata`);
  }
  if (fixture.codecs) {
    check(isDeepStrictEqual(events.blocks.map((info) => info.codec), fixture.codecs), `${label}: codecs`);
  }
}

// Slices the frames out of an archive the way a Range-request client would.
function framesOf(archive) {
  const view = new DataView(archive.buffer, archive.byteOffset, archive.byteLength);
  const frames = [];
  let offset = 16 + view.getUint32(12, true) + 32;
  while (view.getUint32(offset, true) === 0x324b4c42) {
    const size = archon.BLOCK_HEADER_SIZE + view.getUint32(offset + 28, true) + view.getUint32(offset + 24, true);
    frames.push(archive.subarray(offset, offset + size));
    offset += size;
  }
  return frames;
}

async function testFrames(fixture, archive) {
  const label = `${fixture.name} decodeFrame`;
  const frames = framesOf(archive);
  const decoded = [];
  for (const frame of frames) decoded.push(await archon.decodeFrame(frame));
  check(decoded.length === fixture.blocks, `${label}: frame count`);
  check(sha(concat(decoded.map((block) => block.data))) === fixture.sha256, `${label}: data`);
  check(decoded.every((block) => block.data.length === block.originalSize), `${label}: sizes`);
  if (fixture.block_ids) check(isDeepStrictEqual(decoded.map((b) => String(b.id)), fixture.block_ids), `${label}: ids`);
  if (fixture.block_metadata) {
    check(isDeepStrictEqual(decoded.map((b) => b.metadata), fixture.block_metadata), `${label}: metadata`);
  }
  if (fixture.codecs) check(isDeepStrictEqual(decoded.map((b) => b.codec), fixture.codecs), `${label}: codecs`);

  const frame = frames[0];
  const flipped = new Uint8Array(frame);
  flipped[flipped.length - 1] ^= 1;
  await expectError(archon.decodeFrame(flipped), "block checksum mismatch", `${label}: corrupted payload`);
  if (decoded[0].codec === "raw") {
    const unverified = await archon.decodeFrame(flipped, { verify: false });
    check(unverified.data.length === decoded[0].originalSize && sha(unverified.data) !== sha(decoded[0].data),
      `${label}: verify:false skips the checksum`);
  }
  await expectError(archon.decodeFrame(concat([frame, Uint8Array.of(0)])), "length mismatch", `${label}: extra byte`);
  await expectError(archon.decodeFrame(frame.subarray(0, -1)), "length mismatch", `${label}: missing byte`);
  await expectError(archon.decodeFrame(frame.subarray(0, 10)), "Truncated", `${label}: truncated struct`);
  const marker = new Uint8Array(frame);
  marker[3] = 0x33;
  await expectError(archon.decodeFrame(marker), "Invalid ARCHON block marker", `${label}: marker`);
  const flags = new Uint8Array(frame);
  flags[14] = 1;
  await expectError(archon.decodeFrame(flags), "Unsupported block flags", `${label}: flags`);
}

const decodedOriginals = {};
const throughput = [];

async function testFixtures(manifest) {
  for (const fixture of manifest.fixtures) {
    const archive = readFileSync(join(folder, fixture.file));
    const chunkings = ["whole", "random"];
    if (archive.length <= 400_000) chunkings.push("small");
    if (archive.length <= 16_384) chunkings.push("bytes");
    for (const verify of ["full", "blocks"]) {
      const error = verify === "full" ? fixture.error : fixture.error_blocks;
      for (const chunking of chunkings) {
        if (fixture.speed && verify === "blocks" && chunking !== "whole") continue;
        const label = `${fixture.name} verify=${verify} chunks=${chunking}`;
        if (error) {
          await expectError(streamDecode(archive, chunking, { verify }), error, label);
        } else {
          const result = await streamDecode(archive, chunking, { verify });
          checkDecoded(fixture, archive, result, label);
          if (fixture.speed) decodedOriginals[fixture.name] = result.data;
        }
      }
      const label = `${fixture.name} verify=${verify} decompress()`;
      if (error) {
        await expectError(archon.decompress(archive, { verify }), error, label);
      } else if (!fixture.speed) {
        check(sha(await archon.decompress(archive, { verify })) === fixture.sha256, label);
      } else {
        const start = startClock();
        const data = await archon.decompress(archive, { verify });
        throughput.push(`THROUGHPUT decode verify=${verify} (${fixture.name}: ${archive.length} -> ${data.length} bytes): `
          + measure(data.length, start));
        check(sha(data) === fixture.sha256, label);
      }
    }
    if (fixture.frames) await testFrames(fixture, archive);
  }
}

// ------------------------------------------------------------- other decoders

async function testDecoderApi(manifest) {
  const fixture = manifest.fixtures.find((entry) => entry.name === "text");
  const archive = readFileSync(join(folder, fixture.file));

  const header = archon.parseHeader(archive);
  check(isDeepStrictEqual(header.metadata, fixture.header_metadata)
    && header.size === 16 + archive.readUInt32LE(12) + 32, "parseHeader");
  await expectError(Promise.resolve().then(() => archon.parseHeader(archive.subarray(0, 20))), "Truncated",
    "parseHeader truncated");

  const decoder = new archon.ArchonDecoder();
  await expectError(decoder.push("not bytes"), "Uint8Array", "push(string) is rejected");
  const parts = [];
  for (const chunk of chunked(archive, "random", 9)) parts.push(...(await decoder.push(chunk)));
  const summary = await decoder.end();
  check(sha(concat(parts)) === fixture.sha256 && summary.blockCount === fixture.blocks && decoder.eof,
    "ArchonDecoder push/end");
  check(isDeepStrictEqual(await decoder.end(), summary), "ArchonDecoder.end() is idempotent");
  await expectError(decoder.push(Uint8Array.of(0)), "Trailing bytes", "push after the footer");

  const concurrent = new archon.ArchonDecoder();
  const pending = [...chunked(archive, "random", 3)].map((chunk) => concurrent.push(chunk));
  const outputs = (await Promise.all(pending)).flat();
  await concurrent.end();
  check(sha(concat(outputs)) === fixture.sha256, "ArchonDecoder serializes unawaited pushes");

  let reported = 0, emitted = 0, ordered = true;
  const emitting = new archon.ArchonDecoder({ onblock: () => { reported += 1; } });
  for (const chunk of chunked(archive, "small", 4)) {
    const returned = await emitting.push(chunk, () => { emitted += 1; ordered &&= reported === emitted; });
    ordered &&= returned.length === 0;
  }
  await emitting.end();
  check(ordered && emitted === fixture.blocks, "push(chunk, emit) emits each block right after its onblock");

  const incomplete = new archon.ArchonDecoder();
  await incomplete.push(archive.subarray(0, -1));
  await expectError(incomplete.end(), "Truncated", "end() before the footer");

  const failed = new archon.ArchonDecoder();
  const magic = Uint8Array.from({ length: 16 }, (_, i) => i + 1);
  await expectError(failed.push(magic), "only v2", "bad magic");
  await expectError(failed.push(archive), "failed earlier", "decoder unusable after an error");

  await expectError(archon.decompress(archive, { maxOutputBytes: 100_000 }), "maxOutputBytes", "maxOutputBytes");
  check(sha(await archon.decompress(archive, { maxOutputBytes: fixture.size })) === fixture.sha256,
    "maxOutputBytes equal to the size");
  await expectError(Promise.resolve().then(() => new archon.ArchonDecoder({ verify: "none" })), "verify",
    "verify option is validated");

  const buffer = archive.buffer.slice(archive.byteOffset, archive.byteOffset + archive.length);
  check(sha(await archon.decompress(buffer)) === fixture.sha256, "ArrayBuffer input");
  check(sha(await archon.decompress(new DataView(buffer))) === fixture.sha256, "DataView input");

  const response = new Response(archive, { headers: { "content-type": archon.MEDIA_TYPE } });
  check(sha(concat(await readAll(archon.decompressResponse(response)))) === fixture.sha256, "decompressResponse");
  const missing = new Response("missing", { status: 404, statusText: "Not Found" });
  await expectError(Promise.resolve().then(() => archon.decompressResponse(missing)), "HTTP 404",
    "decompressResponse rejects HTTP errors");
}

// Emulates a runtime whose DecompressionStream ignores data after the zlib stream and has no zstd.
async function testLenientRuntime(manifest) {
  const original = globalThis.DecompressionStream;
  globalThis.DecompressionStream = class extends TransformStream {
    constructor(format) {
      if (format !== "deflate") throw new TypeError(`Unsupported compression format: ${format}`);
      const parts = [];
      super({
        transform: (chunk) => { parts.push(chunk); },
        flush: (controller) => controller.enqueue(new Uint8Array(zlib.inflateSync(Buffer.concat(parts)))),
      });
    }
  };
  try {
    const lenient = await import("../../web/static/archon.js?lenient-runtime");
    for (const name of ["text", "live", "zlib-trailing-junk"]) {
      const fixture = manifest.fixtures.find((entry) => entry.name === name);
      const archive = readFileSync(join(folder, fixture.file));
      const label = `lenient DecompressionStream: ${name}`;
      if (fixture.error) await expectError(lenient.decompress(archive), "trailing data", label);
      else check(sha(await lenient.decompress(archive)) === fixture.sha256, label);
    }
  } finally {
    globalThis.DecompressionStream = original;
  }
}

// Emulates a runtime with a native, lenient DecompressionStream("zstd") (Firefox >= 138): archon.js
// must use it and still reject every invalid zstd block through its own frame checks.
async function testNativeZstdRuntime(manifest) {
  const original = globalThis.DecompressionStream;
  let used = 0;
  globalThis.DecompressionStream = class extends TransformStream {
    constructor(format) {
      if (format !== "zstd") return new original(format);
      const parts = [];
      super({
        transform: (chunk) => { parts.push(chunk); },
        flush: (controller) => {
          used++;
          controller.enqueue(new Uint8Array(zlib.zstdDecompressSync(Buffer.concat(parts))));
        },
      });
    }
  };
  try {
    const native = await import("../../web/static/archon.js?native-zstd-runtime");
    const fixtures = manifest.fixtures.filter((entry) => entry.name === "big" || entry.name.startsWith("zstd-"));
    for (const fixture of fixtures) {
      const archive = readFileSync(join(folder, fixture.file));
      const label = `native zstd DecompressionStream: ${fixture.name}`;
      if (fixture.error) await expectError(native.decompress(archive), fixture.error, label);
      else check(sha(await native.decompress(archive)) === fixture.sha256, label);
    }
    check(used > 0, "native zstd DecompressionStream is used when available");
  } finally {
    globalThis.DecompressionStream = original;
  }
}

// -------------------------------------------------------------------- SHA-256

async function testSha256() {
  for (let length = 0; length <= 300; length++) {
    const data = randomBytes(length);
    const expected = sha(data);
    check(hex(new archon.Sha256().update(data).digest()) === expected, `Sha256 length ${length}`);
    const hash = new archon.Sha256();
    const next = random(length);
    for (let pos = 0; pos < length; ) {
      const size = Math.floor(next() * 80);
      hash.update(data.subarray(pos, pos + size));
      pos += size;
    }
    check(hex(hash.digest()) === expected, `Sha256 split updates, length ${length}`);
  }
  const resumed = new archon.Sha256().update(Uint8Array.of(1, 2, 3));
  resumed.digest();
  check(hex(resumed.update(Uint8Array.of(4)).digest()) === sha(Uint8Array.of(1, 2, 3, 4)), "Sha256.digest() is not final");
  check(hex(await archon.sha256(Buffer.from("abc"))) === sha(Buffer.from("abc")), "sha256()");

  const large = randomBytes(24 * MiB + 13);
  const start = startClock();
  const digest = new archon.Sha256().update(large).digest();
  throughput.push(`THROUGHPUT Sha256 (${large.length} bytes): ${measure(large.length, start)}`);
  check(hex(digest) === sha(large), "Sha256 large buffer");
}

// ------------------------------------------------------------------- encoding

const archives = [];

function makeText(size, seed) {
  const words = ["archon", "stream", "block", "zlib", "été", "naïve", "flux", "données", "live", "player"];
  const next = random(seed);
  let text = "";
  for (let line = 0; text.length < size; line++) {
    text += `${line} ${Array.from({ length: 8 }, () => words[Math.floor(next() * words.length)]).join(" ")}\n`;
  }
  return new TextEncoder().encode(text).subarray(0, size);
}

async function record(name, archive, original, expected) {
  const file = `js-${name}.archon`;
  writeFileSync(join(folder, file), archive);
  archives.push({ file, size: original.length, sha256: sha(original), ...expected });
  if (original.length <= 4 * MiB) {
    const infos = [];
    const data = await archon.decompress(archive, { onblock: (info) => infos.push(info) });
    check(sha(data) === sha(original), `${file}: JS round trip`);
    check(infos.length === expected.blocks, `${file}: block count ${infos.length}`);
    if (expected.codecs) check(isDeepStrictEqual(infos.map((info) => info.codec), expected.codecs), `${file}: codecs`);
  }
}

const headerOf = (blockSize, mode, extra = {}) => ({ block_size: blockSize, codec: "zlib", mode, ...extra });

async function streamEncode(input, options, chunking) {
  const stream = new archon.ArchonCompressionStream(options);
  const archive = concat(await readAll(sourceOf(chunked(input, chunking, 5)).pipeThrough(stream)));
  check(stream.inputBytes === input.length && stream.outputBytes === archive.length,
    "ArchonCompressionStream counters");
  return { archive, stream };
}

async function testEncoding() {
  const text = makeText(300_000, 11);
  await record("text-default", await archon.compress(text), text,
    { header_metadata: headerOf(archon.DEFAULT_BLOCK_SIZE, "balanced"), blocks: 1, codecs: ["zlib"] });

  const blocks = Math.ceil(text.length / 4096);
  const { archive: small, stream } = await streamEncode(text, { blockSize: 4096, mode: "fast" }, "random");
  check(stream.blocks === blocks, "ArchonCompressionStream cuts blockSize blocks");
  await record("text-4096-stream", small, text, { header_metadata: headerOf(4096, "fast"), blocks });

  const head = text.subarray(0, 5000);
  const { archive: oneByte } = await streamEncode(head, { blockSize: 1000 }, "bytes");
  await record("text-1000-bytes", oneByte, head, { header_metadata: headerOf(1000, "balanced"), blocks: 5 });

  const empty = new Uint8Array(0);
  const emptyArchive = await archon.compress(empty);
  check(emptyArchive.length === archon.parseHeader(emptyArchive).size + 60, "empty archive is header + footer");
  await record("empty", emptyArchive, empty, { header_metadata: headerOf(archon.DEFAULT_BLOCK_SIZE, "balanced"), blocks: 0 });
  const { archive: emptyStream } = await streamEncode(empty, { mode: "ultra" }, "whole");
  await record("empty-stream", emptyStream, empty, { header_metadata: headerOf(archon.DEFAULT_BLOCK_SIZE, "ultra"), blocks: 0 });

  const noise = randomBytes(300_000);
  await record("random", await archon.compress(noise, { blockSize: 65536 }), noise,
    { header_metadata: headerOf(65536, "balanced"), blocks: 5, codecs: Array(5).fill("raw") });

  for (const mode of archon.MODES) {
    const part = text.subarray(0, 50_000);
    await record(`mode-${mode}`, await archon.compress(part, { mode, blockSize: 16384 }), part,
      { header_metadata: headerOf(16384, mode), blocks: 4 });
  }

  const metadata = {
    title: "été ✓ \u{1F600}", nested: { b: 1, a: [1, "x", null, true, { z: 0, y: -1.5 }] }, "\u00e9": "é", A: "first",
  };
  const encoder = new archon.ArchonEncoder({ mode: "streaming", blockSize: 65536, metadata });
  const bigId = 2n ** 63n + 5n;
  const first = text.subarray(0, 40_000);
  const tiny = Uint8Array.of(1, 2, 3, 4, 5);
  const last = text.subarray(40_000, 100_000);
  const header = encoder.header();
  const frames = await Promise.all([ // concurrent calls are committed in call order
    encoder.block(first, { id: bigId, metadata: { time: 1764251234567, key: true } }),
    encoder.block(empty, { id: 7 }),
    encoder.block(tiny, { id: 42, metadata: { init: true } }),
    encoder.block(last),
  ]);
  const custom = concat([header, ...frames, encoder.footer()]);
  check(encoder.outputBytes === custom.length && encoder.blocks === 4 && encoder.inputBytes === 100_005
    && encoder.checksum === hex(custom.subarray(-32)), "ArchonEncoder counters");
  await record("custom-metadata", custom, concat([first, tiny, last]), {
    header_metadata: headerOf(65536, "streaming", metadata), blocks: 4,
    block_ids: [bigId.toString(), "7", "42", "3"], codecs: ["zlib", "raw", "raw", "zlib"],
    block_metadata: [{ time: 1764251234567, key: true }, {}, { init: true }, {}],
  });

  const construct = (options) => Promise.resolve().then(() => new archon.ArchonEncoder(options));
  await expectError(construct({ mode: "turbo" }), "mode", "unknown mode");
  await expectError(construct({ blockSize: 0 }), "blockSize", "blockSize 0");
  await expectError(construct({ blockSize: 8 * MiB + 1 }), "blockSize", "blockSize > 8 MiB");
  await expectError(construct({ metadata: { big: "x".repeat(MiB) } }), "1 MiB", "header metadata limit");
  const misuse = new archon.ArchonEncoder();
  await expectError(misuse.block(tiny), "header", "block() before header()");
  misuse.header();
  await expectError(Promise.resolve().then(() => misuse.header()), "already", "second header()");
  await expectError(misuse.block(tiny, { id: -1 }), "Block id", "negative id");
  await expectError(misuse.block(tiny, { id: 2n ** 64n }), "Block id", "id >= 2**64");
  await expectError(misuse.block(tiny, { metadata: { x: NaN } }), "finite", "NaN metadata");
  await expectError(misuse.block(new Uint8Array(8 * MiB + 1)), "8 MiB", "oversized block");
  const pendingBlock = misuse.block(tiny);
  await expectError(Promise.resolve().then(() => misuse.footer()), "Await", "footer() with a pending block");
  await pendingBlock;
  misuse.footer();
  await expectError(Promise.resolve().then(() => misuse.footer()), "footer", "second footer()");
  await expectError(misuse.block(tiny), "precede the footer", "block() after footer()");
}

async function testBigEncoding() {
  const big = decodedOriginals.big;
  if (!big) return check(false, "big fixture was not decoded");
  const start = startClock();
  const archive = await archon.compress(big, { mode: "fast" });
  throughput.push(`THROUGHPUT encode mode=fast (${big.length} -> ${archive.length} bytes): ${measure(big.length, start)}`);
  await record("big", archive, big, { header_metadata: headerOf(archon.DEFAULT_BLOCK_SIZE, "fast"), blocks: 16 });
}

// ----------------------------------------------------------------------- main

try {
  const manifest = JSON.parse(readFileSync(join(folder, "manifest.json"), "utf8"));
  await testSha256();
  await testFixtures(manifest);
  await testDecoderApi(manifest);
  await testLenientRuntime(manifest);
  if (typeof zlib.zstdDecompressSync === "function") await testNativeZstdRuntime(manifest);
  await testEncoding();
  await testBigEncoding();
} catch (error) {
  check(false, `unexpected exception: ${error?.stack ?? error}`);
}
writeFileSync(join(folder, "js-manifest.json"), JSON.stringify({ archives }, null, 2));
for (const line of throughput) console.log(line);
console.log(`SUMMARY: ${checks} checks, ${failures.length} failures`);
process.exitCode = failures.length ? 1 : 0;
