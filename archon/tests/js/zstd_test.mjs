/**
 * Conformance tests for archon/web/static/zstd.js using vectors written by make_zstd_vectors.py:
 *
 *   python3 archon/tests/js/make_zstd_vectors.py OUTDIR && node archon/tests/js/zstd_test.mjs OUTDIR
 *
 * Valid frames must decode byte-for-byte; invalid frames must raise ZstdError (and fail zstdFrameInfo
 * when their structure is invalid); corrupted frames must raise ZstdError or yield exactly what
 * ARCHON's Python decoder yields. Decoding runs in a worker watched for hangs. Prints a summary and
 * decoding throughput; exits non-zero on any failure.
 */

import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { Worker, isMainThread, parentPort, workerData } from "node:worker_threads";
import { MAX_WINDOW_SIZE, ZstdError, decompressZstd, zstdFrameInfo } from "../../web/static/zstd.js";

const HANG_MS = 30000;

if (isMainThread) watch();
else check(workerData.dir);

function watch() {
  const dir = process.argv[2];
  if (!dir) {
    console.error("usage: node zstd_test.mjs VECTORS_DIR");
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
  const expectZstdError = (name, what, fn) => {
    const result = run(fn);
    if (!(result.error instanceof ZstdError)) {
      const outcome = result.error ? `threw ${describe(result.error)}` : "succeeded";
      fail(name, `${what} ${outcome}, expected ZstdError`);
    }
  };
  const counts = { valid: 0, invalid: 0, corrupt: 0, corruptAccepted: 0, corruptStricter: 0, api: 0 };

  manifest.valid.forEach((vector, index) => {
    progress(vector.file);
    counts.valid++;
    const frame = read(vector.file);
    const expected = plain(vector.plain);
    const info = run(() => zstdFrameInfo(frame));
    if (info.error) fail(vector.file, `zstdFrameInfo threw ${describe(info.error)}`);
    else {
      const { contentSize, windowSize, blocks } = info.value;
      if (contentSize !== vector.size || windowSize !== vector.window || blocks !== vector.blocks) {
        fail(vector.file, `zstdFrameInfo returned ${JSON.stringify(info.value)}`);
      }
    }
    const inputs = [frame];
    if (index % 25 === 0) {
      const padded = new Uint8Array(frame.length + 7);
      padded.set(frame, 3);
      inputs.push(padded.subarray(3, 3 + frame.length), Buffer.from(frame), frame.slice().buffer);
    }
    for (const input of inputs) {
      const result = run(() => decompressZstd(input, vector.size));
      if (result.error) fail(vector.file, `decompressZstd threw ${describe(result.error)}`);
      else if (result.value.constructor !== Uint8Array || !same(result.value, expected)) {
        const at = result.value.findIndex((byte, i) => byte !== expected[i]);
        const lengths = `${result.value.length}/${expected.length}`;
        fail(vector.file, `output differs (length ${lengths}, first at ${at})`);
      }
    }
    if (vector.size < MAX_WINDOW_SIZE) {
      expectZstdError(vector.file, "decompressZstd with a larger expected size",
        () => decompressZstd(frame, vector.size + 1));
    }
  });

  for (const vector of manifest.invalid) {
    progress(vector.file);
    counts.invalid++;
    const frame = read(vector.file);
    const name = `${vector.file} (${vector.reason})`;
    expectZstdError(name, "decompressZstd", () => decompressZstd(frame, vector.size));
    if (vector.structural) expectZstdError(name, "zstdFrameInfo", () => zstdFrameInfo(frame));
    else {
      const info = run(() => zstdFrameInfo(frame));
      if (info.error) fail(name, `zstdFrameInfo threw ${describe(info.error)} for a well-formed structure`);
    }
  }

  for (const vector of manifest.corrupt) {
    progress(`${vector.file} (${vector.source})`);
    counts.corrupt++;
    const frame = read(vector.file);
    const name = `${vector.file} (${vector.source})`;
    const info = run(() => zstdFrameInfo(frame));
    if (info.error && !(info.error instanceof ZstdError)) {
      fail(name, `zstdFrameInfo threw ${describe(info.error)}`);
    }
    const result = run(() => decompressZstd(frame, vector.size));
    if (result.error) {
      if (!(result.error instanceof ZstdError)) fail(name, `decompressZstd threw ${describe(result.error)}`);
      else if (vector.python_sha256) counts.corruptStricter++;
    } else if (!vector.python_sha256) fail(name, "decoded a frame that Python rejects");
    else if (sha256(result.value) !== vector.python_sha256) fail(name, "output differs from Python's");
    else counts.corruptAccepted++;
  }

  progress("API argument checks");
  const empty = manifest.valid.find((vector) => vector.size === 0);
  const emptyFrame = read(empty.file);
  for (const size of [-1, 1.5, NaN, Infinity, "0", null, undefined, MAX_WINDOW_SIZE + 1]) {
    counts.api++;
    expectZstdError(`expectedSize ${String(size)}`, "decompressZstd", () => decompressZstd(emptyFrame, size));
  }
  for (const input of ["abc", null, undefined, 42, [0x28, 0xb5, 0x2f, 0xfd], {}]) {
    counts.api++;
    expectZstdError(`input ${JSON.stringify(input)}`, "decompressZstd", () => decompressZstd(input, 0));
    expectZstdError(`input ${JSON.stringify(input)}`, "zstdFrameInfo", () => zstdFrameInfo(input));
  }
  const error = run(() => decompressZstd(new Uint8Array(3), 0)).error;
  if (!(error instanceof Error) || error.name !== "ZstdError") fail("ZstdError", "wrong error class or name");

  for (const vector of manifest.bench) {
    const frame = read(vector.file);
    const expected = plain(vector.plain);
    const times = [];
    for (let i = 0; i < 12; i++) {
      progress(`benchmark ${vector.file}`);
      const start = performance.now();
      const out = decompressZstd(frame, vector.size);
      times.push(performance.now() - start);
      if (i === 0 && !same(out, expected)) fail(vector.file, "benchmark output differs");
    }
    times.splice(0, 2); // warm-up
    times.sort((a, b) => a - b);
    const mbps = (ms) => (vector.size / 1e6 / (ms / 1e3)).toFixed(0);
    const level = String(vector.level).padStart(2);
    const ratio = (vector.size / frame.length).toFixed(2);
    log(`throughput level ${level}: ${mbps(times[times.length >> 1])} MB/s median, ${mbps(times[0])} MB/s `
      + `best (${(vector.size / 1048576).toFixed(0)} MiB text, ratio ${ratio})`);
  }

  log(`valid ${counts.valid}, invalid ${counts.invalid}, corrupt ${counts.corrupt} `
    + `(${counts.corruptAccepted} decoded identically to Python, `
    + `${counts.corruptStricter} rejected although Python accepts), API checks ${counts.api}`);
  log(failures.length ? `${failures.length} FAILURES` : "all zstd tests passed");
  parentPort.postMessage({ failures });
}
