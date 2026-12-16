/**
 * Strict LZMA2 decoder for ARCHON lzma blocks (codec 3), with the delta and x86 filters.
 *
 * Dependency-free ES module (no build step, no eval, no WebAssembly) for browsers, Service Workers
 * and Node.js >= 20. An lzma block payload is one filter byte (0 none, 1 x86, 2 delta followed by
 * the distance minus one), then a raw LZMA2 stream (liblzma FORMAT_RAW, 8 MiB dictionary), the
 * format written by archon/core/entropy_coder.py:
 *
 *   const block = decompressLzma(payload, originalSize);
 *
 * Validation follows liblzma, so this decoder accepts exactly what ARCHON's Python reader accepts:
 * the first chunk must reset the dictionary, the first LZMA chunk must set properties
 * (lc + lp <= 4), each range coder must start with a zero byte, decode exactly its chunk's sizes
 * and end with a zero code; matches stay inside the dictionary and the chunk, the end-of-payload
 * marker is refused, and the stream must end with its end byte, no trailing bytes and exactly the
 * expected size. Anything else raises LzmaError. Output is never written past the expected size.
 */

export const DICT_SIZE = 8 * 1024 * 1024;

const FILTER_NONE = 0;
const FILTER_X86 = 1;
const FILTER_DELTA = 2;

const TOP = 1 << 24;
const PROB_INIT = 1024;
const MATCH_MIN = 2;
const END_POS_MODEL = 14;

// Probability layout (one Uint16Array): fixed models, then 0x300 literal models per context.
const IS_MATCH = 0; // [state << 4 | posState]
const IS_REP = 192;
const IS_REP_G0 = 204;
const IS_REP_G1 = 216;
const IS_REP_G2 = 228;
const IS_REP0_LONG = 240; // [state << 4 | posState]
const POS_SLOT = 432; // [lenState][64]
const SPEC_POS = 688; // 115 reverse bit-tree models for distances below 128
const ALIGN = 803; // 16
const LEN = 819; // choice, choice2, low[16][8], mid[16][8], high[256]
const REP_LEN = 1333;
const LITERAL = 1847;
const LEN_CHOICE2 = 1;
const LEN_LOW = 2;
const LEN_MID = 130;
const LEN_HIGH = 258;

/** Error raised for invalid, corrupted, truncated or unsupported lzma block data. */
export class LzmaError extends Error {
  constructor(message, options) {
    super(message, options);
    this.name = "LzmaError";
  }
}

function fail(message) {
  throw new LzmaError(`Invalid lzma block: ${message}`);
}

function toBytes(data) {
  if (data instanceof Uint8Array && data.constructor === Uint8Array) return data;
  if (ArrayBuffer.isView(data)) return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
  if (data instanceof ArrayBuffer) return new Uint8Array(data);
  throw new LzmaError("lzma input must be a Uint8Array");
}

/**
 * Parse the filter header of an lzma block payload.
 * @returns {{filter: "none"|"x86"|"delta", distance: number, offset: number}} `offset` is where
 *   the LZMA2 stream starts; `distance` is the delta distance (0 without the delta filter).
 */
export function lzmaFilterInfo(bytes) {
  const src = toBytes(bytes);
  if (src.length === 0) fail("missing filter byte");
  switch (src[0]) {
    case FILTER_NONE: return { filter: "none", distance: 0, offset: 1 };
    case FILTER_X86: return { filter: "x86", distance: 0, offset: 1 };
    case FILTER_DELTA:
      if (src.length < 2) fail("missing delta distance");
      return { filter: "delta", distance: src[1] + 1, offset: 2 };
    default: fail("unknown filter");
  }
}

const pastEnd = () => fail("LZMA chunk reads past its compressed size");

/**
 * LZMA decoder state kept across the chunks of one LZMA2 stream.
 *
 * The range decoder (liblzma's rc_* macros, normalized after each bit instead of before, which
 * is equivalent once the chunk end is normalized too) is written out inline in chunk(): V8 keeps
 * `range` and `code` in registers that way, several times faster than method calls on an object.
 * Every inline copy is the same five lines, marked "bit".
 */
class LzmaState {
  constructor() {
    this.probs = new Uint16Array(LITERAL + (0x300 << 4));
    this.lc = this.lp = this.pb = 0;
    this.state = this.rep0 = this.rep1 = this.rep2 = this.rep3 = 0;
    this.code = this.inPos = 0;
    // An empty chunk gives the code after chunk()'s loop type feedback before the loop gets hot:
    // without it, V8 reuses on-stack-replaced code that deoptimizes at the end of every chunk.
    this.chunk(new Uint8Array(5), 0, 5, new Uint8Array(0), 0, 0, 0);
  }

  setProperties(byte) {
    if (byte > 224) fail("invalid LZMA properties");
    const pb = Math.floor(byte / 45);
    const lp = Math.floor((byte % 45) / 9);
    const lc = byte % 9;
    if (lc + lp > 4) fail("invalid LZMA properties");
    this.lc = lc;
    this.lp = lp;
    this.pb = pb;
  }

  reset() {
    this.probs.fill(PROB_INIT, 0, LITERAL + (0x300 << (this.lc + this.lp)));
    this.state = 0;
    this.rep0 = this.rep1 = this.rep2 = this.rep3 = 0;
  }

  /**
   * Decode the LZMA chunk src[inStart, inEnd) (range coder included) into out[start, start + size).
   * Leaves the final range coder code and input position in this.code and this.inPos.
   */
  chunk(src, inStart, inEnd, out, start, size, dictStart) {
    if (inEnd - inStart < 5) fail("truncated range coder");
    if (src[inStart] !== 0) fail("range coder must start with a zero byte");
    const probs = this.probs;
    const lc = this.lc;
    const lcShift = 8 - lc;
    const lpMask = (1 << this.lp) - 1;
    const pbMask = (1 << this.pb) - 1;
    const end = start + size;
    let state = this.state;
    let rep0 = this.rep0;
    let rep1 = this.rep1;
    let rep2 = this.rep2;
    let rep3 = this.rep3;
    let range = 0xffffffff;
    let code = ((src[inStart + 1] << 24) | (src[inStart + 2] << 16) | (src[inStart + 3] << 8) | src[inStart + 4]) >>> 0;
    let inPos = inStart + 5;
    let pos = start;
    let index = 0;
    let prob = 0;
    let bound = 0;
    let bit = 0;
    while (pos < end) {
      const rel = pos - dictStart;
      const posState = rel & pbMask;
      index = IS_MATCH + (state << 4) + posState;
      prob = probs[index];
      bound = Math.imul(range >>> 11, prob) >>> 0;
      if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
      else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
      if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
      if (bit === 0) {
        const prev = pos > dictStart ? out[pos - 1] : 0;
        const base = LITERAL + 0x300 * (((rel & lpMask) << lc) + (prev >>> lcShift));
        let symbol = 1;
        if (state >= 7) {
          let match = out[pos - rep0 - 1];
          for (;;) {
            const matchBit = (match >>> 7) & 1;
            match <<= 1;
            index = base + 0x100 + (matchBit << 8) + symbol;
            prob = probs[index];
            bound = Math.imul(range >>> 11, prob) >>> 0;
            if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
            else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
            if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
            symbol = (symbol << 1) | bit;
            if (matchBit !== bit || symbol >= 0x100) break;
          }
        }
        while (symbol < 0x100) {
          index = base + symbol;
          prob = probs[index];
          bound = Math.imul(range >>> 11, prob) >>> 0;
          if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
          else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
          if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
          symbol = (symbol << 1) | bit;
        }
        out[pos++] = symbol;
        state = state < 4 ? 0 : state < 10 ? state - 3 : state - 6;
        continue;
      }

      index = IS_REP + state;
      prob = probs[index];
      bound = Math.imul(range >>> 11, prob) >>> 0;
      if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
      else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
      if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
      const newMatch = bit === 0;
      let lenBase = LEN;
      if (newMatch) {
        state = state < 7 ? 7 : 10;
      } else {
        if (pos === dictStart) fail("repeated match in an empty dictionary");
        index = IS_REP_G0 + state;
        prob = probs[index];
        bound = Math.imul(range >>> 11, prob) >>> 0;
        if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
        else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
        if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
        if (bit === 0) {
          index = IS_REP0_LONG + (state << 4) + posState;
          prob = probs[index];
          bound = Math.imul(range >>> 11, prob) >>> 0;
          if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
          else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
          if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
          if (bit === 0) {
            if (rep0 >= rel) fail("match distance beyond the dictionary");
            out[pos] = out[pos - rep0 - 1];
            pos++;
            state = state < 7 ? 9 : 11;
            continue;
          }
        } else {
          let dist;
          index = IS_REP_G1 + state;
          prob = probs[index];
          bound = Math.imul(range >>> 11, prob) >>> 0;
          if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
          else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
          if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
          if (bit === 0) {
            dist = rep1;
          } else {
            index = IS_REP_G2 + state;
            prob = probs[index];
            bound = Math.imul(range >>> 11, prob) >>> 0;
            if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
            else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
            if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
            if (bit === 0) {
              dist = rep2;
            } else {
              dist = rep3;
              rep3 = rep2;
            }
            rep2 = rep1;
          }
          rep1 = rep0;
          rep0 = dist;
        }
        lenBase = REP_LEN;
        state = state < 7 ? 8 : 11;
      }

      // Match length: choice bits, then a 3-bit (low, mid) or 8-bit (high) bit tree.
      index = lenBase;
      prob = probs[index];
      bound = Math.imul(range >>> 11, prob) >>> 0;
      if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
      else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
      if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
      let treeBase = lenBase + LEN_LOW + (posState << 3);
      let treeBits = 3;
      let len = 0;
      if (bit === 1) {
        index = lenBase + LEN_CHOICE2;
        prob = probs[index];
        bound = Math.imul(range >>> 11, prob) >>> 0;
        if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
        else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
        if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
        if (bit === 0) {
          treeBase = lenBase + LEN_MID + (posState << 3);
          len = 8;
        } else {
          treeBase = lenBase + LEN_HIGH;
          treeBits = 8;
          len = 16;
        }
      }
      let m = 1;
      for (let i = 0; i < treeBits; i++) {
        index = treeBase + m;
        prob = probs[index];
        bound = Math.imul(range >>> 11, prob) >>> 0;
        if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
        else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
        if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
        m = (m << 1) | bit;
      }
      len += m - (1 << treeBits);

      if (newMatch) {
        // Distance: a 6-bit slot, then reverse bit trees and direct bits (liblzma's rc_direct
        // unsigned arithmetic, also on corrupt input where code >= range).
        treeBase = POS_SLOT + ((len < 3 ? len : 3) << 6);
        m = 1;
        for (let i = 0; i < 6; i++) {
          index = treeBase + m;
          prob = probs[index];
          bound = Math.imul(range >>> 11, prob) >>> 0;
          if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
          else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
          if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
          m = (m << 1) | bit;
        }
        const slot = m - 64;
        let dist = slot;
        if (slot >= 4) {
          const bits = (slot >>> 1) - 1;
          dist = (2 | (slot & 1)) << bits;
          let reverseBits = bits;
          if (slot < END_POS_MODEL) {
            treeBase = SPEC_POS + dist - slot;
          } else {
            let direct = 0;
            for (let i = bits - 4; i > 0; i--) {
              range >>>= 1;
              const rest = (code - range) >>> 0;
              const one = (rest >>> 31) ^ 1;
              code = one ? rest : (rest + range) >>> 0;
              direct = (direct << 1) | one;
              if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
            }
            dist = (dist + (direct << 4)) >>> 0;
            treeBase = ALIGN;
            reverseBits = 4;
          }
          m = 1;
          let reverse = 0;
          for (let i = 0; i < reverseBits; i++) {
            index = treeBase + m;
            prob = probs[index];
            bound = Math.imul(range >>> 11, prob) >>> 0;
            if (code < bound) { range = bound; probs[index] = prob + ((2048 - prob) >>> 5); bit = 0; }
            else { range = (range - bound) >>> 0; code = (code - bound) >>> 0; probs[index] = prob - (prob >>> 5); bit = 1; }
            if (range < TOP) { if (inPos >= inEnd) pastEnd(); range = (range << 8) >>> 0; code = ((code << 8) | src[inPos++]) >>> 0; }
            m = (m << 1) | bit;
            reverse |= bit << i;
          }
          dist = (dist + reverse) >>> 0;
          if (dist === 0xffffffff) fail("end-of-payload marker in an LZMA2 chunk");
        }
        rep3 = rep2;
        rep2 = rep1;
        rep1 = rep0;
        rep0 = dist;
      }

      if (rep0 >= rel) fail("match distance beyond the dictionary");
      len += MATCH_MIN;
      if (len > end - pos) fail("match crosses the end of its LZMA2 chunk");
      let from = pos - rep0 - 1;
      if (len > 32 && rep0 >= len) {
        out.copyWithin(pos, from, from + len);
        pos += len;
      } else {
        const stop = pos + len;
        while (pos < stop) out[pos++] = out[from++];
      }
    }
    this.code = code;
    this.inPos = inPos;
    this.state = state;
    this.rep0 = rep0;
    this.rep1 = rep1;
    this.rep2 = rep2;
    this.rep3 = rep3;
  }
}

/** Decode a raw LZMA2 stream from src[offset:] into exactly `size` bytes. */
function decodeLzma2(src, offset, size) {
  const out = new Uint8Array(size);
  const lzma = new LzmaState();
  let pos = offset;
  let outPos = 0;
  let dictStart = 0;
  let needDictReset = true;
  let needProperties = true;
  for (;;) {
    if (pos >= src.length) fail("truncated LZMA2 stream");
    const control = src[pos++];
    if (control === 0x00) break;
    if (control >= 0xe0 || control === 0x01) {
      needProperties = true;
      needDictReset = true;
    } else if (needDictReset) {
      fail("the first LZMA2 chunk must reset the dictionary");
    }
    if (needDictReset) {
      dictStart = outPos;
      needDictReset = false;
    }
    if (control >= 0x80) {
      if (pos + 4 > src.length) fail("truncated LZMA2 chunk header");
      const unpacked = ((control & 0x1f) << 16) + (src[pos] << 8) + src[pos + 1] + 1;
      const packed = (src[pos + 2] << 8) + src[pos + 3] + 1;
      pos += 4;
      const reset = control >>> 5;
      if (reset >= 6) {
        if (pos >= src.length) fail("truncated LZMA2 chunk header");
        lzma.setProperties(src[pos++]);
        needProperties = false;
      } else if (needProperties) {
        fail("LZMA2 chunk needs properties");
      }
      if (reset >= 5) lzma.reset();
      if (unpacked > size - outPos) fail("decoded size exceeds the original size");
      if (packed > src.length - pos) fail("truncated LZMA2 chunk");
      lzma.chunk(src, pos, pos + packed, out, outPos, unpacked, dictStart);
      if (lzma.code !== 0) fail("LZMA chunk does not end with a finished range coder");
      if (lzma.inPos !== pos + packed) fail("LZMA chunk is shorter than its compressed size");
      pos += packed;
      outPos += unpacked;
    } else {
      if (control > 0x02) fail("invalid LZMA2 control byte");
      if (pos + 2 > src.length) fail("truncated LZMA2 chunk header");
      const length = (src[pos] << 8) + src[pos + 1] + 1;
      pos += 2;
      if (length > size - outPos) fail("decoded size exceeds the original size");
      if (length > src.length - pos) fail("truncated uncompressed LZMA2 chunk");
      out.set(src.subarray(pos, pos + length), outPos);
      pos += length;
      outPos += length;
    }
  }
  if (pos !== src.length) fail("trailing data after the LZMA2 stream");
  if (outPos !== size) fail("decoded size mismatch");
  return out;
}

function deltaDecode(buffer, distance) {
  for (let i = distance; i < buffer.length; i++) buffer[i] = (buffer[i] + buffer[i - distance]) & 0xff;
}

const X86_ALLOWED = [true, true, true, false, true, false, false, false];
const X86_BIT = [0, 1, 2, 2, 3, 3, 3, 3];
const isMsByte = (b) => b === 0 || b === 0xff;

/** XZ Utils x86 branch converter, decoding direction, start offset 0 (src/liblzma/simple/x86.c). */
function x86Decode(buffer) {
  const size = buffer.length;
  if (size < 5) return;
  let prevMask = 0;
  let prevPos = -5;
  const limit = size - 5;
  let pos = 0;
  while (pos <= limit) {
    let b = buffer[pos];
    if (b !== 0xe8 && b !== 0xe9) {
      pos++;
      continue;
    }
    const offset = pos - prevPos;
    prevPos = pos;
    if (offset > 5) {
      prevMask = 0;
    } else {
      for (let i = 0; i < offset; i++) prevMask = (prevMask & 0x77) << 1;
    }
    b = buffer[pos + 4];
    if (isMsByte(b) && X86_ALLOWED[(prevMask >>> 1) & 7] && (prevMask >>> 1) < 0x10) {
      let src = ((b << 24) | (buffer[pos + 3] << 16) | (buffer[pos + 2] << 8) | buffer[pos + 1]) >>> 0;
      let dest;
      for (;;) {
        dest = (src - (pos + 5)) >>> 0;
        if (prevMask === 0) break;
        const i = X86_BIT[prevMask >>> 1];
        b = (dest >>> (24 - i * 8)) & 0xff;
        if (!isMsByte(b)) break;
        src = (dest ^ (2 ** (32 - i * 8) - 1)) >>> 0;
      }
      buffer[pos + 4] = ~(((dest >>> 24) & 1) - 1) & 0xff;
      buffer[pos + 3] = dest >>> 16;
      buffer[pos + 2] = dest >>> 8;
      buffer[pos + 1] = dest;
      pos += 5;
      prevMask = 0;
    } else {
      pos++;
      prevMask |= 1;
      if (isMsByte(b)) prevMask |= 0x10;
    }
  }
}

/**
 * Decode one ARCHON lzma block payload to exactly `expectedSize` bytes (at most 8 MiB).
 * @returns {Uint8Array}
 */
export function decompressLzma(bytes, expectedSize) {
  const src = toBytes(bytes);
  if (!Number.isInteger(expectedSize) || expectedSize < 0 || expectedSize > DICT_SIZE) {
    throw new LzmaError("expected size must be between 0 and 8 MiB");
  }
  const { filter, distance, offset } = lzmaFilterInfo(src);
  const out = decodeLzma2(src, offset, expectedSize);
  if (filter === "delta") deltaDecode(out, distance);
  else if (filter === "x86") x86Decode(out);
  return out;
}
