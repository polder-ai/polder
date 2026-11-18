/**
 * Test helper: synthetic PNG files built in memory (a real deflate stream of transparent RGBA
 * rows, real CRCs), and ways to break them. Imported only from *.spec.ts files.
 */

import { crc32, deflateSync } from 'node:zlib';

import { LOGO_ICON_SIZES, LOGO_VARIANTS, type LogoVariant } from '@polder-ai/shared-types';

export const PNG_SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

/** One chunk: length, type, data, CRC over type and data. */
export function chunk(type: string, data: Buffer = Buffer.alloc(0)): Buffer {
  const length = Buffer.alloc(4);
  length.writeUInt32BE(data.length);
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(body));
  return Buffer.concat([length, body, crc]);
}

/** IHDR data: 8-bit RGBA unless told otherwise. */
export function ihdr(width: number, height: number, bitDepth = 8, colorType = 6): Buffer {
  const data = Buffer.alloc(13);
  data.writeUInt32BE(width, 0);
  data.writeUInt32BE(height, 4);
  data[8] = bitDepth;
  data[9] = colorType;
  return chunk('IHDR', data);
}

/** The IDAT of a fully transparent RGBA image. */
export function idat(width: number, height: number): Buffer {
  return chunk('IDAT', deflateSync(Buffer.alloc(height * (1 + width * 4))));
}

export interface PngParts {
  /** Chunks between IHDR and IDAT. */
  before?: Buffer[];
  /** Chunks between IDAT and IEND. */
  after?: Buffer[];
}

/** A valid RGBA PNG of `width` x `height`. */
export function png(width: number, height: number, parts: PngParts = {}): Buffer {
  return Buffer.concat([
    PNG_SIGNATURE,
    ihdr(width, height),
    ...(parts.before ?? []),
    idat(width, height),
    ...(parts.after ?? []),
    chunk('IEND'),
  ]);
}

/** A valid file for each variant: the icons at their size, the logo 300 x 80. */
export function logoSet(): Map<LogoVariant, Buffer> {
  return new Map(
    LOGO_VARIANTS.map((v) => {
      const side = v === 'logo' ? null : LOGO_ICON_SIZES[v];
      return [v, side === null ? png(300, 80) : png(side, side)];
    }),
  );
}
