/**
 * The structure check of an uploaded logo file (ADR 0012): is this buffer one plain, still PNG of
 * the size its variant must have? Pure TypeScript, no decoding: the gateway never inflates or
 * renders an uploaded image, it only walks the chunk list.
 *
 *   - the 8-byte PNG signature (a JPEG or anything else named .png fails here);
 *   - IHDR first, 13 bytes long, with a valid bit depth and color type, compression and filter
 *     method 0, interlace 0 or 1;
 *   - the exact width and height of an icon variant (LOGO_ICON_SIZES), or for `logo` a longest
 *     side of at most LOGO_MAX_SIDE;
 *   - every chunk complete, with a well-formed type and a matching CRC-32;
 *   - only the chunk types of ALLOWED_CHUNKS: the critical four and the color and resolution
 *     ancillaries a canvas encoder writes. Animation (APNG: acTL, fcTL, fdAT), text (tEXt, iTXt,
 *     zTXt), Exif and any unknown or private chunk are refused, so no markup or script can ride
 *     along in a chunk the browser ignores. Each ancillary type may appear once (the PNG
 *     specification allows no repeats of these), and an iCCP profile is at most ICCP_MAX_BYTES;
 *   - PLTE where the color type needs it and nowhere it is forbidden, IDAT present and in one
 *     run;
 *   - IEND last, empty, and nothing after it (an HTML page appended to a PNG fails here).
 *
 * Each variant also has a byte cap (LOGO_VARIANT_MAX_BYTES), checked before the walk.
 *
 * Errors are plain Errors whose message says what is wrong in English, for the `fieldErrors` of
 * the 400 `invalid_logo`. Messages never quote file bytes beyond a 4-letter chunk type, and only
 * one made of ASCII letters.
 */

import { crc32 } from 'node:zlib';

import {
  LOGO_ICON_SIZES,
  LOGO_MAX_SIDE,
  LOGO_VARIANTS,
  type LogoVariant,
} from '@polder-ai/shared-types';

const SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
/** Length, type and CRC around a chunk's data. */
const CHUNK_OVERHEAD = 12;
const IHDR_LENGTH = 13;
/** PNG's own limit on a chunk length and on a dimension (2^31 - 1). */
const PNG_MAX_UINT = 0x7fffffff;
/** Largest iCCP chunk: a compressed sRGB or Display P3 profile is a few kilobytes. */
export const ICCP_MAX_BYTES = 64 * 1024;

/**
 * The most bytes a variant may have. Room for an RGBA image stored with no compression at all
 * (width x height x 4, a filter byte per row, deflate block overhead) plus an ICC profile; a
 * canvas encoder compresses, so real files stay far below.
 */
export const LOGO_VARIANT_MAX_BYTES: Readonly<Record<LogoVariant, number>> = {
  logo: 4_608 * 1024,
  'favicon-16': 16 * 1024,
  'favicon-32': 32 * 1024,
  'apple-touch-icon': 256 * 1024,
  'icon-192': 256 * 1024,
  'icon-512': 1_536 * 1024,
  'icon-maskable-512': 1_536 * 1024,
};

/** The largest cap: the upload's per-file limit before the per-variant check. */
export const LOGO_FILE_MAX_BYTES = Math.max(...LOGO_VARIANTS.map((v) => LOGO_VARIANT_MAX_BYTES[v]));

/** Chunk types a logo may carry; anything else is refused. */
const ALLOWED_CHUNKS: ReadonlySet<string> = new Set([
  // Critical.
  'IHDR',
  'PLTE',
  'IDAT',
  'IEND',
  // Transparency, color space and resolution: what browsers' canvas encoders write.
  'tRNS',
  'cHRM',
  'gAMA',
  'iCCP',
  'sBIT',
  'sRGB',
  'cICP',
  'mDCV',
  'cLLI',
  'bKGD',
  'pHYs',
  // Apple's parallel-decoding hint. Kept on the assumption that Safari's canvas encoder writes
  // it; not verified yet (a browser check of the upload in Safari decides).
  'iDOT',
]);

/** Why a known but unwanted chunk type is refused. */
const REFUSED_CHUNKS: Readonly<Record<string, string>> = {
  acTL: 'an animated PNG (APNG) is not accepted',
  fcTL: 'an animated PNG (APNG) is not accepted',
  fdAT: 'an animated PNG (APNG) is not accepted',
  tEXt: 'text chunks (tEXt) are not accepted',
  iTXt: 'text chunks (iTXt) are not accepted',
  zTXt: 'text chunks (zTXt) are not accepted',
  eXIf: 'Exif metadata (eXIf) is not accepted',
};

/** Valid bit depths per color type (PNG spec, table 11.1). */
const BIT_DEPTHS: Readonly<Record<number, readonly number[]>> = {
  0: [1, 2, 4, 8, 16],
  2: [8, 16],
  3: [1, 2, 4, 8],
  4: [8, 16],
  6: [8, 16],
};

export interface PngInfo {
  width: number;
  height: number;
}

/**
 * Checks `buf` as the logo file `variant` and returns its dimensions; throws an Error saying
 * what is wrong.
 */
export function checkLogoPng(variant: LogoVariant, buf: Buffer): PngInfo {
  const max = LOGO_VARIANT_MAX_BYTES[variant];
  if (buf.length > max) {
    throw new Error(`is larger than ${max} bytes (${buf.length})`);
  }
  const info = checkPngStructure(buf);
  if (variant === 'logo') {
    if (Math.max(info.width, info.height) > LOGO_MAX_SIDE) {
      throw new Error(
        `must be at most ${LOGO_MAX_SIDE} pixels on its longest side, got ` +
          `${info.width}x${info.height}`,
      );
    }
  } else {
    const side = LOGO_ICON_SIZES[variant];
    if (info.width !== side || info.height !== side) {
      throw new Error(`must be ${side}x${side} pixels, got ${info.width}x${info.height}`);
    }
  }
  return info;
}

/** The structure walk of the module docstring, without the size rules of a variant. */
export function checkPngStructure(buf: Buffer): PngInfo {
  if (buf.length < SIGNATURE.length || !buf.subarray(0, SIGNATURE.length).equals(SIGNATURE)) {
    throw new Error('is not a PNG file (no PNG signature)');
  }
  let offset = SIGNATURE.length;
  let info: PngInfo | null = null;
  let colorType = -1;
  let seenPlte = false;
  /** 0: no IDAT yet, 1: in the IDAT run, 2: after it. */
  let idat = 0;
  /** Ancillary chunk types seen so far: each may appear once. */
  const seen = new Set<string>();

  while (offset < buf.length) {
    if (buf.length - offset < CHUNK_OVERHEAD) throw new Error('is truncated');
    const length = buf.readUInt32BE(offset);
    if (length > PNG_MAX_UINT) throw new Error('has a chunk with an invalid length');
    const typeBytes = buf.subarray(offset + 4, offset + 8);
    if (!typeBytes.every((b) => (b >= 0x41 && b <= 0x5a) || (b >= 0x61 && b <= 0x7a))) {
      throw new Error('has a chunk with an invalid type');
    }
    const type = typeBytes.toString('ascii');
    const end = offset + CHUNK_OVERHEAD + length;
    if (end > buf.length) throw new Error('is truncated');
    const dataStart = offset + 8;
    const stored = buf.readUInt32BE(dataStart + length);
    if (crc32(buf.subarray(offset + 4, dataStart + length)) !== stored) {
      throw new Error(`has a ${type} chunk with a wrong CRC`);
    }

    if (info === null) {
      if (type !== 'IHDR') throw new Error('does not start with an IHDR chunk');
      if (length !== IHDR_LENGTH) throw new Error('has an IHDR chunk of the wrong length');
      const ihdr = parseIhdr(buf.subarray(dataStart, dataStart + length));
      info = { width: ihdr.width, height: ihdr.height };
      colorType = ihdr.colorType;
      offset = end;
      continue;
    }

    const refused = REFUSED_CHUNKS[type];
    if (refused !== undefined) throw new Error(refused);
    if (!ALLOWED_CHUNKS.has(type)) throw new Error(`has a ${type} chunk, which is not accepted`);

    switch (type) {
      case 'IHDR':
        throw new Error('has more than one IHDR chunk');
      case 'PLTE':
        if (seenPlte) throw new Error('has more than one PLTE chunk');
        if (idat !== 0) throw new Error('has a PLTE chunk after the image data');
        if (colorType === 0 || colorType === 4) {
          throw new Error('has a PLTE chunk its color type forbids');
        }
        if (length === 0 || length % 3 !== 0 || length > 256 * 3) {
          throw new Error('has a PLTE chunk of the wrong length');
        }
        seenPlte = true;
        break;
      case 'IDAT':
        if (idat === 2) throw new Error('has image data (IDAT) that is not in one run');
        if (colorType === 3 && !seenPlte) throw new Error('has a palette color type but no PLTE');
        idat = 1;
        break;
      case 'IEND':
        if (length !== 0) throw new Error('has an IEND chunk with data');
        if (idat === 0) throw new Error('has no image data (IDAT)');
        if (end !== buf.length) throw new Error('has bytes after the IEND chunk');
        return info;
      default:
        if (seen.has(type)) throw new Error(`has more than one ${type} chunk`);
        seen.add(type);
        if (type === 'iCCP' && length > ICCP_MAX_BYTES) {
          throw new Error(`has an iCCP chunk larger than ${ICCP_MAX_BYTES} bytes`);
        }
        if (idat === 1) idat = 2;
    }
    offset = end;
  }
  throw new Error(info === null ? 'is truncated' : 'is truncated (no IEND chunk)');
}

interface Ihdr {
  width: number;
  height: number;
  colorType: number;
}

function parseIhdr(data: Buffer): Ihdr {
  const width = data.readUInt32BE(0);
  const height = data.readUInt32BE(4);
  const bitDepth = data[8] as number;
  const colorType = data[9] as number;
  if (width === 0 || height === 0 || width > PNG_MAX_UINT || height > PNG_MAX_UINT) {
    throw new Error('has an invalid width or height');
  }
  if (!(BIT_DEPTHS[colorType] ?? []).includes(bitDepth)) {
    throw new Error('has an invalid bit depth or color type');
  }
  if (data[10] !== 0 || data[11] !== 0 || (data[12] !== 0 && data[12] !== 1)) {
    throw new Error('has an invalid compression, filter or interlace method');
  }
  return { width, height, colorType };
}
