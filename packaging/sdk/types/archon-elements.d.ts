// Type definitions for the ARCHON SDK web components (archon-elements.js).

import type { ArchonClient, Job, StoredFile } from "./archon-client.js";

export { ArchonClient } from "./archon-client.js";

export interface ConfigureOptions {
  client?: ArchonClient | null;
  server?: string | null;
  token?: string | null;
  /** URL of your backend returning a fresh integration token (text, or JSON {token}). */
  tokenUrl?: string | null;
  getToken?: (() => string | Promise<string>) | null;
}

/** Connection used by every element without its own server / token / token-url attributes. */
export declare function configure(options?: ConfigureOptions): void;
export declare function formatSize(bytes: number | null | undefined): string;
export declare function formatRatio(stored: number, size: number, locale?: string): string;
export declare function parseSize(text: string | number | null | undefined): number | null;

export type Labels = Partial<Record<
  "drop" | "browse" | "compressing" | "uploading" | "queued" | "running" | "done" | "failed" | "cancelled"
  | "tooLarge" | "rejected" | "cancel" | "download" | "empty" | "loading" | "saved" | "name" | "size" | "stored"
  | "error", string>>;

declare class ArchonElement extends HTMLElement {
  /** The ArchonClient used (from attributes, configure(), or assigned). */
  client: ArchonClient;
  /** Texts shown: assign to translate or reword ({ratio}, {size}, {message} placeholders). */
  labels: Labels;
}

export declare class ArchonUploader extends ArchonElement {
  disabled: boolean;
  /** Files selected in manual mode, waiting for upload(). */
  pending: File[];
  /** Stored name for each file (default: prefix attribute + file name). */
  rename: ((file: File) => string) | null;
  upload(files?: Iterable<File>): Promise<Array<StoredFile | Job | null>>;
  abort(): void;
  clear(): void;
}

export declare class ArchonPlayer extends ArchonElement {
  name: string | null;
  /** The inner <video>, <audio>, <img> or <iframe>. */
  readonly media: HTMLVideoElement | HTMLAudioElement | HTMLImageElement | HTMLIFrameElement | null;
  play(): Promise<void> | undefined;
  pause(): void;
  reload(): Promise<void>;
}

export declare class ArchonFiles extends ArchonElement {
  readonly files: StoredFile[];
  refresh(): Promise<void>;
}

export interface ArchonEventMap {
  "archon-upload-start": CustomEvent<{ file: File; name: string }>;
  "archon-progress": CustomEvent<{ file: File; name: string; phase: "compress" | "upload" | "process";
    fraction: number | null; loaded?: number; total?: number | null; job?: Job }>;
  "archon-job": CustomEvent<{ file: File; name: string; job: Job }>;
  "archon-uploaded": CustomEvent<{ file: File; name: string; result: StoredFile }>;
  "archon-error": CustomEvent<{ file?: File; name?: string; error: Error }>;
  "archon-select": CustomEvent<{ file?: StoredFile; files?: File[] }>;
  "archon-ready": CustomEvent<{ name: string; kind: string; url: string }>;
}

declare global {
  interface HTMLElementTagNameMap {
    "archon-uploader": ArchonUploader;
    "archon-player": ArchonPlayer;
    "archon-files": ArchonFiles;
  }
  interface HTMLElementEventMap extends ArchonEventMap {}
}
