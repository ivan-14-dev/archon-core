/**
 * Conformance tests for archon/web/static/lzma.js using vectors written by make_lzma_vectors.py:
 *
 *   python3 archon/tests/js/make_lzma_vectors.py OUTDIR && node archon/tests/js/lzma_test.mjs OUTDIR
 *
 * Valid payloads must decode byte-for-byte; invalid payloads must raise LzmaError; mutated and
 * spliced payloads must decode exactly when ARCHON's Python reader (liblzma) accepts them and raise
 * LzmaError when it rejects them: the decoder must be neither more lenient nor stricter. Decoding
 * runs in a worker watched for hangs. Prints a summary and decoding throughput; exits non-zero on
 * any failure.
 */

import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { Worker, isMainThread, parentPort, workerData } from "node:worker_threads";
import { DICT_SIZE, LzmaError, decompressLzma, lzmaFilterInfo } from "../../web/static/lzma.js";

const HANG_MS = 30000;

if (isMainThread) watch();
else check(workerData.dir);

function watch() {
  const dir = process.argv[2];
  if (!dir) {
    console.error("usage: node lzma_test.mjs VECTORS_DIR");
    process.exit(2);
  }
  const worker = new Worker(new URL(import.meta.url), { workerData: { dir } });
  let current = "startup";
  let last = Date.now();
  let done = false;
  const timer = setInterval(() => {
    if (Date.now() - last < HANG_MS) return;
    console.error(`FAIL: decoder made no progress for ${HANG_MS / 1000} s on ${current}`);
    process.exitCode = 1;
    clearInterval(timer);
    worker.terminate();
  }, 1000);
  worker.on("message", (message) => {
    last = Date.now();
    if (message.current) current = message.current;
    if (message.log) console.log(message.log);
    if (message.failures) {
      done = true;
      for (const failure of message.failures.slice(0, 50)) console.error(`FAIL: ${failure}`);
      if (message.failures.length > 50) console.error(`... ${message.failures.length - 50} more failures`);
      if (message.failures.length) process.exitCode = 1;
    }
  });
  worker.on("error", (error) => {
    console.error(`FAIL: worker crashed on ${current}:`, error);
    process.exitCode = 1;
  });
  worker.on("exit", () => {
    clearInterval(timer);
    if (!done) process.exitCode = 1;
  });
}

function check(dir) {
  const manifest = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
  const read = (file) => new Uint8Array(readFileSync(join(dir, file)));
  const plains = new Map();
  const plain = (file) => plains.get(file) ?? plains.set(file, read(file)).get(file);
  const failures = [];
  const fail = (name, message) => failures.push(`${name}: ${message}`);
  const progress = (current) => parentPort.postMessage({ current });
  const log = (line) => parentPort.postMessage({ log: line });
  const describe = (error) => `${error?.name}: ${error?.message}`;
  const run = (fn) => {
    try {
      return { value: fn() };
    } catch (error) {
      return { error };
    }
  };
  const same = (a, b) => a.length === b.length && Buffer.from(a.buffer, a.byteOffset, a.length).equals(b);
  const sha256 = (bytes) => createHash("sha256").update(bytes).digest("hex");
  const expectLzmaError = (name, what, fn) => {
    const result = run(fn);
    if (!(result.error instanceof LzmaError)) {
      const outcome = result.error ? `threw ${describe(result.error)}` : "succeeded";
      fail(name, `${what} ${outcome}, expected LzmaError`);
    }
    return result.error;
  };
  const counts = { valid: 0, invalid: 0, corrupt: 0, corruptAccepted: 0, api: 0 };
  const filters = new Set();

  manifest.valid.forEach((vector, index) => {
    progress(vector.file);
    counts.valid++;
    const payload = read(vector.file);
    const expected = plain(vector.plain);
    const name = `${vector.file} (${vector.source})`;
    const info = run(() => lzmaFilterInfo(payload));
    if (info.error) fail(name, `lzmaFilterInfo threw ${describe(info.error)}`);
    else if (info.value.filter !== vector.filter || info.value.distance !== vector.distance) {
      fail(name, `lzmaFilterInfo returned ${JSON.stringify(info.value)}`);
    }
    filters.add(vector.filter);
    const inputs = [payload];
    if (index % 25 === 0) {
      const padded = new Uint8Array(payload.length + 7);
      padded.set(payload, 3);
      inputs.push(padded.subarray(3, 3 + payload.length), Buffer.from(payload), payload.slice().buffer);
    }
    for (const input of inputs) {
      const result = run(() => decompressLzma(input, vector.size));
      if (result.error) fail(name, `decompressLzma threw ${describe(result.error)}`);
      else if (result.value.constructor !== Uint8Array || !same(result.value, expected)) {
        const at = result.value.findIndex((byte, i) => byte !== expected[i]);
        fail(name, `output differs (length ${result.value.length}/${expected.length}, first at ${at})`);
      }
    }
    if (payload.length > 1 && payload[payload.length - 1] === 0) {
      expectLzmaError(name, "decompressLzma with a larger expected size", () => decompressLzma(payload, vector.size + 1));
    }
  });

  for (const vector of manifest.invalid) {
    progress(vector.file);
    counts.invalid++;
    const name = `${vector.file} (${vector.reason})`;
    const error = expectLzmaError(name, "decompressLzma", () => decompressLzma(read(vector.file), vector.size));
    if (error instanceof LzmaError && !error.message.startsWith("Invalid lzma block: ")) {
      fail(name, `unexpected message ${error.message}`);
    }
  }

  for (const vector of manifest.corrupt) {
    progress(`${vector.file} (${vector.source})`);
    counts.corrupt++;
    const name = `${vector.file} (${vector.source})`;
    const result = run(() => decompressLzma(read(vector.file), vector.size));
    if (result.error) {
      if (!(result.error instanceof LzmaError)) fail(name, `decompressLzma threw ${describe(result.error)}`);
      else if (vector.python_sha256) fail(name, `rejected (${result.error.message}) although Python accepts it`);
    } else if (!vector.python_sha256) fail(name, "decoded a payload that Python rejects");
    else if (sha256(result.value) !== vector.python_sha256) fail(name, "output differs from Python's");
    else counts.corruptAccepted++;
  }

  progress("API argument checks");
  const empty = read(manifest.valid.find((vector) => vector.size === 0).file);
  for (const size of [-1, 1.5, NaN, Infinity, "0", null, undefined, DICT_SIZE + 1]) {
    counts.api++;
    expectLzmaError(`expectedSize ${String(size)}`, "decompressLzma", () => decompressLzma(empty, size));
  }
  for (const input of ["abc", null, undefined, 42, [0, 0], {}]) {
    counts.api++;
    expectLzmaError(`input ${JSON.stringify(input)}`, "decompressLzma", () => decompressLzma(input, 0));
    expectLzmaError(`input ${JSON.stringify(input)}`, "lzmaFilterInfo", () => lzmaFilterInfo(input));
  }
  const error = run(() => decompressLzma(new Uint8Array(0), 0)).error;
  if (!(error instanceof Error) || error.name !== "LzmaError") fail("LzmaError", "wrong error class or name");
  for (const filter of ["none", "x86", "delta"]) {
    if (!filters.has(filter)) fail("coverage", `no valid vector uses the ${filter} filter`);
  }

  for (const vector of manifest.bench) {
    const payload = read(vector.file);
    const expected = plain(vector.plain);
    const times = [];
    for (let i = 0; i < 7; i++) {
      progress(`benchmark ${vector.file}`);
      const start = performance.now();
      const out = decompressLzma(payload, vector.size);
      times.push(performance.now() - start);
      if (i === 0 && !same(out, expected)) fail(vector.file, "benchmark output differs");
    }
    times.splice(0, 2); // warm-up
    times.sort((a, b) => a - b);
    const mbps = (ms) => (vector.size / 1e6 / (ms / 1e3)).toFixed(0);
    log(`throughput ${vector.source}: ${mbps(times[times.length >> 1])} MB/s median, ${mbps(times[0])} MB/s best `
      + `(${(vector.size / 1048576).toFixed(0)} MiB)`);
  }

  log(`valid ${counts.valid}, invalid ${counts.invalid}, corrupt ${counts.corrupt} `
    + `(${counts.corruptAccepted} decoded identically to Python), API checks ${counts.api}`);
  log(failures.length ? `${failures.length} FAILURES` : "all lzma tests passed");
  parentPort.postMessage({ failures });
}
