/**
 * ARCHON SDK: HTTP API client for browsers, Node.js 18+, Deno and Bun.
 *
 * One ES module without dependencies, served by every ARCHON service at
 * /sdk/archon-client.js (CORS enabled) and published as @archon/sdk.
 *
 *   import { ArchonClient } from "https://archon.example.com/sdk/archon-client.js";
 *
 *   const archon = new ArchonClient({
 *     server: "https://archon.example.com",
 *     getToken: async () => (await fetch("/api/archon-token")).text(),  // minted by YOUR backend
 *   });
 *   const job = await archon.upload(input.files[0], {
 *     compression: "background",                       // or "server", "client", "auto"
 *     onProgress: ({ phase, fraction }) => bar.value = fraction,
 *   });
 *   const stored = await archon.waitJob(job);
 *   video.src = await archon.mediaUrl(stored.name);    // seekable, decompressed by the service
 *
 * Credentials: browsers and mobile apps get an integration token (atk_...),
 * minted by a backend holding an API key (POST /v1/tokens, createToken() or
 * `archon token create`): it is limited to scopes, file names, a size, web
 * origins and a lifetime. Never ship an API key to a browser.
 *
 * Compression of an upload:
 *   "server"      raw bytes; the service compresses during the request
 *   "background"  raw bytes; the service answers 202 with a job at once and
 *                 compresses afterwards (waitJob(), webhooks job.completed)
 *   "client"      compressed here (zlib blocks, ./archon.js loaded on demand),
 *                 the service only verifies the archive: less upload traffic
 *   "auto"        what the token imposes, else "server"
 */

export const SDK_VERSION = "2.6.0";
export const MEDIA_TYPE = "application/vnd.archon";
export const COMPRESSION = Object.freeze(["auto", "server", "background", "client"]);
export const MODES = Object.freeze(["fast", "balanced", "ultra", "boost", "streaming"]);
export const CODECS = Object.freeze(["auto", "zstd", "zlib", "lzma"]);

/** The service answered with an error status (`status`, server `message`, parsed `body`). */
export class ArchonApiError extends Error {
  constructor(status, message, body = null) {
    super(message);
    this.name = "ArchonApiError";
    this.status = status;
    this.body = body;
  }
}

function base64UrlDecode(text) {
  const base64 = text.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (text.length % 4)) % 4);
  if (typeof atob === "function") {
    const binary = atob(base64);
    return new TextDecoder().decode(Uint8Array.from(binary, (char) => char.charCodeAt(0)));
  }
  return globalThis.Buffer.from(base64, "base64").toString("utf8");
}

/**
 * Claims of an integration token, read WITHOUT verifying it (the service
 * does): `{id, account, scopes, expires, names, media, maxBytes, processing,
 * mode, codec, origins, label}`; null when `token` is not an atk_ token.
 */
export function tokenClaims(token) {
  if (typeof token !== "string" || !token.startsWith("atk_")) return null;
  try {
    const claims = JSON.parse(base64UrlDecode(token.slice(4).split(".")[0]));
    return {
      id: claims.id, account: claims.a, scopes: claims.s ?? [], issued: claims.iat ?? null, expires: claims.exp,
      names: claims.n ?? [], media: claims.t ?? [], maxBytes: claims.x ?? null, processing: claims.p ?? null,
      mode: claims.m ?? null, codec: claims.c ?? null, origins: claims.o ?? [], label: claims.l ?? null,
    };
  } catch {
    return null;
  }
}

/** True when `result` (returned by upload) is a background job rather than a stored file. */
export function isJob(result) {
  return Boolean(result) && typeof result.status === "string" && typeof result.id === "string"
    && result.id.startsWith("job_");
}

const nowSeconds = () => Date.now() / 1000;
const sleep = (ms, signal) => new Promise((resolve, reject) => {
  if (signal?.aborted) return reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
  const timer = setTimeout(resolve, ms);
  signal?.addEventListener("abort", () => {
    clearTimeout(timer);
    reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
  }, { once: true });
});

function byteLength(body) {
  if (body == null) return 0;
  if (typeof Blob !== "undefined" && body instanceof Blob) return body.size;
  if (body instanceof ArrayBuffer) return body.byteLength;
  if (ArrayBuffer.isView(body)) return body.byteLength;
  if (typeof body === "string") return new TextEncoder().encode(body).length;
  return null;
}

function fileName(body) {
  return typeof body?.name === "string" && body.name ? body.name.split(/[\\/]/).pop() : null;
}

async function toBlob(body) {
  if (typeof Blob !== "undefined" && body instanceof Blob) return body;
  if (typeof ReadableStream !== "undefined" && body instanceof ReadableStream) return new Response(body).blob();
  return new Blob([body]);
}

/** Client of one ARCHON service. */
export class ArchonClient {
  #token;
  #getToken;
  #apiKey;
  #fetch;
  #headers;
  #refreshing = null;

  /**
   * @param {object} options
   * @param {string} [options.server] service URL ("" = this page's origin), with its path prefix if any
   * @param {string} [options.token] integration token (atk_...)
   * @param {() => string|Promise<string>} [options.getToken] called for a (new) token when none is valid
   * @param {string} [options.apiKey] API key: servers only (Node.js, Deno, Bun)
   * @param {typeof fetch} [options.fetch] fetch implementation
   * @param {Record<string,string>} [options.headers] extra headers on every request
   * @param {RequestCredentials} [options.credentials] cookies: "same-origin" (default, console sessions), "include", "omit"
   */
  constructor({ server = "", token = null, getToken = null, apiKey = null, fetch: fetchImpl = null, headers = {},
    credentials = "same-origin" } = {}) {
    this.server = String(server).replace(/\/+$/, "");
    this.#token = token;
    this.#getToken = getToken;
    this.#apiKey = apiKey;
    this.#fetch = fetchImpl ?? (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    if (!this.#fetch) throw new TypeError("No fetch() available: pass { fetch }");
    this.#headers = { ...headers };
    this.credentials = credentials;
  }

  /** The current integration token (null until getToken() was called). */
  get token() { return this.#token; }

  /** Replace the integration token (e.g. after your backend refreshed it). */
  setToken(token) { this.#token = token; }

  /** Claims of the current token, unverified (see tokenClaims). */
  get claims() { return tokenClaims(this.#token); }

  async #credential(refresh = false) {
    if (this.#apiKey) return this.#apiKey;
    const claims = tokenClaims(this.#token);
    const stale = !this.#token || (claims && claims.expires - nowSeconds() < 15);
    if (this.#getToken && (refresh || stale)) {
      this.#refreshing ??= Promise.resolve(this.#getToken()).finally(() => { this.#refreshing = null; });
      this.#token = String(await this.#refreshing).trim();
    }
    return this.#token;
  }

  /** Absolute URL of an API path. */
  endpoint(path, query = {}) {
    const base = this.server || (typeof location !== "undefined" ? location.origin : "");
    const url = new URL(base + path, typeof location !== "undefined" ? location.href : undefined);
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null && value !== false) url.searchParams.set(key, String(value));
    }
    return url.toString();
  }

  #filePath(name, suffix = "") {
    if (!name) throw new TypeError("A file name is required");
    return `/v1/files/${encodeURIComponent(name)}${suffix}`;
  }

  /**
   * Call the API; JSON responses are parsed, errors throw ArchonApiError.
   * `raw: true` returns the fetch Response. `onUploadProgress(loaded, total)`
   * uses XMLHttpRequest when available (browsers) to report upload progress.
   */
  async request(method, path, { query, body, headers = {}, signal, raw = false, onUploadProgress } = {}) {
    for (let attempt = 0; ; attempt++) {
      const credential = await this.#credential(attempt > 0);
      const all = { ...this.#headers, ...headers };
      if (credential) all.Authorization = `Bearer ${credential}`;
      const url = this.endpoint(path, query);
      const response = onUploadProgress && typeof XMLHttpRequest !== "undefined"
        ? await this.#xhr(method, url, body, all, signal, onUploadProgress)
        : await this.#fetch(url, { method, body, headers: all, signal, credentials: this.credentials });
      if (response.status === 401 && attempt === 0 && this.#getToken && !this.#apiKey) continue;
      if (!response.ok) {
        let payload = null;
        try { payload = await response.json(); } catch { /* not JSON */ }
        throw new ArchonApiError(response.status, payload?.error || response.statusText || `HTTP ${response.status}`,
          payload);
      }
      if (raw) return response;
      if (response.status === 204) return null;
      const type = response.headers.get("Content-Type") || "";
      return type.includes("json") ? response.json() : response.text();
    }
  }

  #xhr(method, url, body, headers, signal, onUploadProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open(method, url);
      xhr.withCredentials = this.credentials === "include";
      xhr.responseType = "text";
      for (const [name, value] of Object.entries(headers)) xhr.setRequestHeader(name, value);
      xhr.upload.onprogress = (event) => onUploadProgress(event.loaded, event.lengthComputable ? event.total : null);
      xhr.onload = () => {
        const responseHeaders = new Headers();
        for (const line of xhr.getAllResponseHeaders().trim().split(/[\r\n]+/)) {
          const at = line.indexOf(":");
          if (at > 0) responseHeaders.append(line.slice(0, at).trim(), line.slice(at + 1).trim());
        }
        const status = xhr.status;
        resolve(new Response(status === 204 || status === 304 ? null : xhr.responseText,
          { status, statusText: xhr.statusText, headers: responseHeaders }));
      };
      xhr.onerror = () => reject(new TypeError(`Network error: ${method} ${url}`));
      xhr.onabort = () => reject(signal?.reason ?? new DOMException("Aborted", "AbortError"));
      if (signal) {
        if (signal.aborted) return xhr.abort();
        signal.addEventListener("abort", () => xhr.abort(), { once: true });
      }
      xhr.send(body ?? null);
    });
  }

  // -- Service --------------------------------------------------------------------

  /** Service description: version, modes, codecs, limits, integration endpoints. */
  info(options) { return this.request("GET", "/v1/info", options); }

  /** The account of the credential (and the token's limits). */
  account(options) { return this.request("GET", "/v1/account", options); }

  // -- Files ----------------------------------------------------------------------

  /**
   * Store a File, Blob, ArrayBuffer, typed array, string or ReadableStream.
   *
   * Returns the stored file `{name, size, stored_size, blocks, ...}`, or a
   * job `{id: "job_...", status: "queued", ...}` for background processing
   * (see isJob, waitJob; `wait: true` waits for it).
   *
   * @param {object} [options]
   * @param {string} [options.name] stored name (default: the File name)
   * @param {"auto"|"server"|"background"|"client"} [options.compression]
   * @param {string} [options.mode] fast, balanced, ultra, boost, streaming
   * @param {string} [options.codec] auto, zstd, zlib, lzma (server compression)
   * @param {number} [options.blockSize] bytes per block
   * @param {boolean} [options.overwrite] false: fail (412) if the name exists
   * @param {boolean} [options.wait] background: wait for the job, return the stored file
   * @param {(p: {phase: string, loaded: number, total: number|null, fraction: number|null}) => void} [options.onProgress]
   *   phases: "compress" (client), "upload", "process" (background, with wait)
   * @param {AbortSignal} [options.signal]
   */
  async upload(body, { name, compression = "auto", mode, codec, blockSize, overwrite = true, wait = false,
    onProgress, signal } = {}) {
    name = name || fileName(body);
    if (!name) throw new TypeError("upload() needs { name } for data without a file name");
    if (!COMPRESSION.includes(compression)) throw new TypeError(`Unknown compression: ${compression}`);
    if (compression === "auto") {
      await this.#credential();
      compression = { background: "background", client: "client" }[this.claims?.processing] ?? "server";
    }
    const report = (phase, loaded, total) => onProgress?.({
      phase, loaded, total, fraction: total ? Math.min(1, loaded / total) : null,
    });
    const headers = { "Content-Type": "application/octet-stream" };
    if (!overwrite) headers["If-None-Match"] = "*";
    const query = { mode, codec, block_size: blockSize };
    let payload = await toBlob(body);
    if (compression === "client") {
      payload = await this.compress(payload, { mode, blockSize, signal,
        onProgress: (loaded, total) => report("compress", loaded, total) });
      headers["Content-Type"] = MEDIA_TYPE;
      delete query.codec;
    } else if (compression === "background") {
      query.background = 1;
      headers.Prefer = "respond-async";
    }
    const result = await this.request("PUT", this.#filePath(name), {
      query, body: payload, headers, signal,
      onUploadProgress: onProgress ? (loaded, total) => report("upload", loaded, total ?? payload.size) : undefined,
    });
    if (isJob(result) && wait) {
      return this.waitJob(result, { signal, onProgress: (job) => report("process", job.progress ?? 0, 1) });
    }
    return result;
  }

  /**
   * Compress a Blob here into an ARCHON archive (a Blob of MEDIA_TYPE):
   * zlib blocks through CompressionStream, `mode` is recorded.
   */
  async compress(blob, { mode = "balanced", blockSize, onProgress, signal } = {}) {
    const { ArchonCompressionStream } = await import("./archon.js");
    const source = await toBlob(blob);
    let loaded = 0;
    const counter = new TransformStream({
      transform(chunk, controller) {
        if (signal?.aborted) throw signal.reason ?? new DOMException("Aborted", "AbortError");
        loaded += chunk.byteLength;
        onProgress?.(loaded, source.size);
        controller.enqueue(chunk);
      },
    });
    const options = blockSize ? { mode, blockSize } : { mode };
    const archive = source.stream().pipeThrough(counter).pipeThrough(new ArchonCompressionStream(options));
    return new Blob([await new Response(archive).arrayBuffer()], { type: MEDIA_TYPE });
  }

  /** Stored files `{files: [...]}`; `pattern` filters names with * and ? wildcards. */
  async files({ pattern, signal } = {}) {
    const listing = await this.request("GET", "/v1/files", { signal });
    if (!pattern) return listing;
    const regex = new RegExp(`^${pattern.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*")
      .replace(/\?/g, ".")}$`);
    return { ...listing, files: listing.files.filter((item) => regex.test(item.name)) };
  }

  /** Description of a stored file: sizes, blocks, media type, ETag. */
  stat(name, options) { return this.request("GET", this.#filePath(name, "/info"), options); }

  /** Delete a stored file. */
  delete(name, { signal } = {}) { return this.request("DELETE", this.#filePath(name), { signal }); }

  /**
   * Download a stored file as a Blob. `verify: true` fetches the archive and
   * checks every block here (needs ./archon.js); otherwise the service
   * decompresses. `onProgress({loaded, total, fraction})`.
   */
  async download(name, { verify = false, onProgress, signal } = {}) {
    const response = await this.request("GET", this.#filePath(name, verify ? "/archive" : ""), { signal, raw: true });
    const total = Number(response.headers.get("Content-Length")) || null;
    let loaded = 0;
    let stream = response.body.pipeThrough(new TransformStream({
      transform(chunk, controller) {
        loaded += chunk.byteLength;
        onProgress?.({ loaded, total, fraction: total ? loaded / total : null });
        controller.enqueue(chunk);
      },
    }));
    if (verify) {
      const { ArchonDecompressionStream } = await import("./archon.js");
      stream = stream.pipeThrough(new ArchonDecompressionStream());
    }
    const type = verify ? "application/octet-stream" : response.headers.get("Content-Type") || "";
    return new Blob([await new Response(stream).arrayBuffer()], { type });
  }

  /**
   * URL of a stored file for <video>, <img>, <a download>: decompressed by
   * the service, with Range support. Carries the integration token
   * (?token=, read scope) when there is one; with an API key, use
   * mediaUrl() (signed link) instead: keys never go into URLs.
   */
  url(name, { archive = false, download = false } = {}) {
    const token = tokenClaims(this.#token) ? this.#token : null;
    return this.endpoint(this.#filePath(name, archive ? "/archive" : ""), { token, download: download ? 1 : null });
  }

  /** Like url(), after fetching a token if needed; signed link (ttl seconds) with an API key. */
  async mediaUrl(name, { ttl = 3600, archive = false, download = false } = {}) {
    await this.#credential();
    if (this.#apiKey) {
      const link = await this.link(name, { ttl });
      const url = new URL(archive ? link.archive_url : link.url);
      if (download) url.searchParams.set("download", "1");
      return url.toString();
    }
    return this.url(name, { archive, download });
  }

  /**
   * Signed link: works without credentials until it expires (a token's links
   * end with the token). Returns `{url, archive_url, player_url, expires}`.
   */
  async link(name, { ttl = 3600, signal } = {}) {
    const link = await this.request("POST", this.#filePath(name, "/link"), { query: { ttl }, signal });
    const absolute = (path) => (path ? new URL(path, this.endpoint("/")).toString() : null);
    return { ...link, url: absolute(link.path), archive_url: absolute(link.archive_path),
      player_url: absolute(link.player_path) };
  }

  // -- Background jobs ------------------------------------------------------------

  /** Background uploads, newest first: `status` queued, running, done, failed or cancelled. */
  async jobs({ status, all = false, limit, signal } = {}) {
    return (await this.request("GET", "/v1/jobs", { query: { status, all: all ? 1 : null, limit }, signal })).jobs;
  }

  /** One job: `{id, status, progress, name, result, error, ...}`. */
  job(id, options) { return this.request("GET", `/v1/jobs/${encodeURIComponent(id)}`, options); }

  /** Cancel a queued or running job (a finished one is forgotten); returns it. */
  cancelJob(id, options) { return this.request("DELETE", `/v1/jobs/${encodeURIComponent(id)}`, options); }

  /**
   * Wait for a job; returns the stored file. Throws ArchonApiError when the
   * job fails or is cancelled, and a TimeoutError after `timeout` ms.
   */
  async waitJob(job, { interval = 1000, timeout, onProgress, signal } = {}) {
    const id = typeof job === "string" ? job : job.id;
    const deadline = timeout ? Date.now() + timeout : null;
    for (;;) {
      const record = await this.job(id, { signal });
      onProgress?.(record);
      if (record.status === "done") return record.result;
      if (record.status === "failed" || record.status === "cancelled") {
        const error = record.error ?? {};
        throw new ArchonApiError(error.status ?? 409, error.message ?? `Job ${record.status}`, record);
      }
      if (deadline && Date.now() >= deadline) {
        throw new DOMException(`Job ${id} still ${record.status}`, "TimeoutError");
      }
      await sleep(interval, signal);
    }
  }

  // -- Integration tokens ---------------------------------------------------------

  /**
   * Mint an integration token (backends with an API key, or a console
   * session): `{scopes, ttl, names, media, maxBytes, processing, mode, codec,
   * origins, label, account, webhook}`. Returns `{token: "atk_...", id, expires, ...}`.
   */
  createToken({ maxBytes, ...options } = {}) {
    const body = { ...options, max_bytes: maxBytes };
    for (const key of Object.keys(body)) if (body[key] === undefined || body[key] === null) delete body[key];
    return this.request("POST", "/v1/tokens", {
      body: JSON.stringify(body), headers: { "Content-Type": "application/json" },
    });
  }

  /** Tokens issued for this account (`all`: every account, administrators). */
  async tokens({ all = false, limit, signal } = {}) {
    return (await this.request("GET", "/v1/tokens", { query: { all: all ? 1 : null, limit }, signal })).tokens;
  }

  /** Revoke a token by id (tok_...) or value (atk_...); default: the token this client uses. */
  revokeToken(id = "self", options) {
    const claims = tokenClaims(id);
    return this.request("DELETE", `/v1/tokens/${encodeURIComponent(claims ? claims.id : id)}`, options);
  }
}

export default ArchonClient;
