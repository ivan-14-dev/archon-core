// Type definitions for the ARCHON SDK HTTP client (archon-client.js).

export declare const SDK_VERSION: string;
export declare const MEDIA_TYPE: "application/vnd.archon";
export declare const COMPRESSION: readonly Compression[];
export declare const MODES: readonly Mode[];
export declare const CODECS: readonly Codec[];

export type Compression = "auto" | "server" | "background" | "client";
export type Mode = "fast" | "balanced" | "ultra" | "boost" | "streaming";
export type Codec = "auto" | "zstd" | "zlib" | "lzma";
export type Scope = "upload" | "read" | "list" | "delete" | "share";
export type Processing = "inline" | "background" | "client";
export type JobStatus = "queued" | "running" | "done" | "failed" | "cancelled";
export type UploadBody = Blob | ArrayBuffer | ArrayBufferView | string | ReadableStream<Uint8Array>;

/** The service answered with an error status. */
export declare class ArchonApiError extends Error {
  constructor(status: number, message: string, body?: unknown);
  status: number;
  body: unknown;
}

/** Claims of an integration token, read without verification (the service verifies). */
export interface TokenClaims {
  id: string;
  account: string;
  scopes: Scope[];
  issued: number | null;
  expires: number;
  names: string[];
  media: string[];
  maxBytes: number | null;
  processing: Processing | null;
  mode: Mode | null;
  codec: Codec | null;
  origins: string[];
  label: string | null;
}

export declare function tokenClaims(token: string | null | undefined): TokenClaims | null;
export declare function isJob(result: unknown): result is Job;

/** A stored file (upload result, listing entry, stat). */
export interface StoredFile {
  name: string;
  size: number;
  stored_size: number;
  blocks?: number;
  mode?: string;
  etag?: string;
  media_type?: string;
  [key: string]: unknown;
}

export interface Job {
  id: string;
  status: JobStatus;
  account: string;
  name: string;
  archive: boolean;
  mode: string | null;
  codec: string | null;
  block_size: number | null;
  created: number;
  started: number | null;
  finished: number | null;
  received_bytes: number;
  processed: number;
  /** 0 to 1 */
  progress: number;
  result: StoredFile | null;
  error: { status?: number; message: string } | null;
  token: string | null;
  url: string;
  file_url: string;
}

export interface Progress {
  phase: "compress" | "upload" | "process";
  loaded: number;
  total: number | null;
  fraction: number | null;
}

export interface UploadOptions {
  /** Stored name (default: the File name). Flat names: no / \ < > : " | ? * */
  name?: string;
  compression?: Compression;
  mode?: Mode;
  codec?: Codec;
  blockSize?: number;
  /** false: fail with 412 when the name exists */
  overwrite?: boolean;
  /** background: wait for the job and return the stored file */
  wait?: boolean;
  onProgress?: (progress: Progress) => void;
  signal?: AbortSignal;
}

export interface Link {
  path: string;
  archive_path: string;
  index_path: string;
  player_path: string;
  expires: number;
  /** absolute URLs */
  url: string;
  archive_url: string;
  player_url: string;
}

export interface TokenRequest {
  scopes?: Scope[];
  /** lifetime in seconds */
  ttl?: number;
  /** allowed names, with * and ? wildcards */
  names?: string[];
  /** allowed media types: "video/*", "application/pdf"… */
  media?: string[];
  maxBytes?: number;
  processing?: Processing;
  mode?: Mode;
  codec?: Codec;
  /** web origins allowed to use it (Origin header) */
  origins?: string[];
  label?: string;
  /** administrators: issue for another account */
  account?: string;
  /** also notify this URL of the token's events */
  webhook?: string;
}

export interface CreatedToken {
  token: string;
  id: string;
  account: string;
  scopes: Scope[];
  issued: number;
  expires: number;
  names: string[];
  media: string[];
  max_bytes: number | null;
  processing: Processing | null;
  mode: Mode | null;
  codec: Codec | null;
  origins: string[];
  webhook: string | null;
  label: string | null;
  issuer: string | null;
}

export interface TokenEntry {
  id: string;
  account: string;
  issuer: string | null;
  scopes: Scope[];
  label: string | null;
  issued: number;
  expires: number;
  state: "active" | "expired" | "revoked";
}

export interface RequestOptions {
  query?: Record<string, string | number | boolean | null | undefined>;
  body?: BodyInit | null;
  headers?: Record<string, string>;
  signal?: AbortSignal;
  /** return the fetch Response */
  raw?: boolean;
  onUploadProgress?: (loaded: number, total: number | null) => void;
}

export interface ClientOptions {
  /** Service URL with its path prefix ("" = this page's origin). */
  server?: string;
  /** Integration token (atk_...). */
  token?: string | null;
  /** Returns a new token when there is none, it expires, or the service answers 401. */
  getToken?: (() => string | Promise<string>) | null;
  /** API key: servers only (Node.js, Deno, Bun), never in a browser. */
  apiKey?: string | null;
  fetch?: typeof fetch;
  headers?: Record<string, string>;
  credentials?: RequestCredentials;
}

type Signal = { signal?: AbortSignal };

export declare class ArchonClient {
  constructor(options?: ClientOptions);
  server: string;
  credentials: RequestCredentials;
  readonly token: string | null;
  readonly claims: TokenClaims | null;
  setToken(token: string | null): void;
  endpoint(path: string, query?: Record<string, unknown>): string;
  request<T = any>(method: string, path: string, options?: RequestOptions): Promise<T>;

  info(options?: Signal): Promise<Record<string, any>>;
  account(options?: Signal): Promise<Record<string, any>>;

  upload(body: UploadBody, options: UploadOptions & { wait: true }): Promise<StoredFile>;
  upload(body: UploadBody, options?: UploadOptions): Promise<StoredFile | Job>;
  compress(blob: UploadBody, options?: Signal & { mode?: Mode; blockSize?: number;
    onProgress?: (loaded: number, total: number) => void }): Promise<Blob>;
  files(options?: Signal & { pattern?: string }): Promise<{ files: StoredFile[]; [key: string]: unknown }>;
  stat(name: string, options?: Signal): Promise<StoredFile>;
  delete(name: string, options?: Signal): Promise<null>;
  download(name: string, options?: Signal & { verify?: boolean;
    onProgress?: (progress: { loaded: number; total: number | null; fraction: number | null }) => void }): Promise<Blob>;
  url(name: string, options?: { archive?: boolean; download?: boolean }): string;
  mediaUrl(name: string, options?: { ttl?: number; archive?: boolean; download?: boolean }): Promise<string>;
  link(name: string, options?: Signal & { ttl?: number }): Promise<Link>;

  jobs(options?: Signal & { status?: JobStatus; all?: boolean; limit?: number }): Promise<Job[]>;
  job(id: string, options?: Signal): Promise<Job>;
  cancelJob(id: string, options?: Signal): Promise<Job>;
  waitJob(job: string | Job, options?: Signal & { interval?: number; timeout?: number;
    onProgress?: (job: Job) => void }): Promise<StoredFile>;

  createToken(request?: TokenRequest): Promise<CreatedToken>;
  tokens(options?: Signal & { all?: boolean; limit?: number }): Promise<TokenEntry[]>;
  revokeToken(id?: string, options?: Signal): Promise<null>;
}

export default ArchonClient;
