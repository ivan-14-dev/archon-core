// Type definitions for the ARCHON archive codec (archon.js): browsers, Node.js 18+, Deno, Bun.

export type Mode = "fast" | "balanced" | "ultra" | "boost" | "streaming";
type Bytes = ArrayBuffer | ArrayBufferView;

export declare const MEDIA_TYPE: "application/vnd.archon";
export declare const MODES: readonly Mode[];
export declare const DEFAULT_BLOCK_SIZE: number;
export declare const MAX_BLOCK_SIZE: number;

export declare class ArchonError extends Error {}

export interface EncoderOptions {
  mode?: Mode;
  blockSize?: number;
  metadata?: Record<string, unknown>;
  /** chain block digests (default true) */
  chain?: boolean;
}

export interface DecoderOptions {
  /** "full" (default): blocks and whole-archive digest; "blocks": each block only */
  verify?: "full" | "blocks";
  maxOutputBytes?: number;
  onheader?: (header: Record<string, unknown>) => void;
  onblock?: (block: Record<string, unknown>) => void;
  onend?: (footer: Record<string, unknown>) => void;
}

/** Compress into a complete archive (zlib blocks, SHA-256 per block). */
export declare function compress(bytes: Bytes, options?: EncoderOptions): Promise<Uint8Array>;
/** Verify every block and decompress (zstd, zlib and lzma blocks). */
export declare function decompress(bytes: Bytes, options?: DecoderOptions): Promise<Uint8Array>;
/** Decode a fetch() Response carrying an archive, block by block. */
export declare function decompressResponse(response: Response, options?: DecoderOptions): ReadableStream<Uint8Array>;
export declare function sha256(bytes: Bytes): Promise<Uint8Array>;

export declare class ArchonCompressionStream extends TransformStream<Uint8Array, Uint8Array> {
  constructor(options?: EncoderOptions);
  readonly inputBytes: number;
  readonly outputBytes: number;
  readonly blocks: number;
}

export declare class ArchonDecompressionStream extends TransformStream<Uint8Array, Uint8Array> {
  constructor(options?: DecoderOptions);
}
