/**
 * The PNG structure check of an uploaded logo: synthetic files built in the test, valid ones of
 * every variant, and each way a file can be broken, disguised or carry something else.
 */

import { LOGO_VARIANTS } from '@polder-ai/shared-types';

import {
  ICCP_MAX_BYTES,
  LOGO_FILE_MAX_BYTES,
  LOGO_VARIANT_MAX_BYTES,
  checkLogoPng,
  checkPngStructure,
} from './png-check';
import { PNG_SIGNATURE, chunk, idat, ihdr, logoSet, png } from './png.test-utils';

const HTML = Buffer.from('<html><body><script>alert(document.cookie)</script></body></html>');

describe('checkLogoPng', () => {
  it.each([...logoSet()])('accepts a valid %s', (variant, file) => {
    expect(() => checkLogoPng(variant, file)).not.toThrow();
  });

  it('accepts the chunks a canvas encoder writes (sRGB, gAMA, pHYs, iCCP)', () => {
    const file = png(32, 32, {
      before: [
        chunk('sRGB', Buffer.from([0])),
        chunk('gAMA', Buffer.alloc(4)),
        chunk('pHYs', Buffer.alloc(9)),
      ],
    });
    expect(checkLogoPng('favicon-32', file)).toEqual({ width: 32, height: 32 });
  });

  it('accepts a logo of any aspect up to 1024 pixels on its longest side', () => {
    expect(checkLogoPng('logo', png(1024, 200))).toEqual({ width: 1024, height: 200 });
    expect(checkLogoPng('logo', png(64, 1024))).toEqual({ width: 64, height: 1024 });
  });

  it('refuses a logo longer than 1024 pixels', () => {
    expect(() => checkLogoPng('logo', png(1025, 10))).toThrow(/at most 1024 pixels/);
  });

  it.each([
    ['favicon-16', 32, 32],
    ['favicon-32', 16, 16],
    ['apple-touch-icon', 192, 192],
    ['icon-192', 192, 191],
    ['icon-512', 1024, 1024],
    ['icon-maskable-512', 512, 256],
  ] as const)('refuses %s at %ix%i', (variant, w, h) => {
    expect(() => checkLogoPng(variant, png(w, h))).toThrow(/must be \d+x\d+ pixels/);
  });

  it('refuses a file above its variant cap, before reading it', () => {
    const big = png(16, 16, { before: [chunk('iCCP', Buffer.alloc(17 * 1024))] });
    expect(() => checkLogoPng('favicon-16', big)).toThrow(/larger than 16384 bytes/);
  });

  it('caps every variant below the largest cap, which multer enforces first', () => {
    for (const v of LOGO_VARIANTS) {
      expect(LOGO_VARIANT_MAX_BYTES[v]).toBeLessThanOrEqual(LOGO_FILE_MAX_BYTES);
    }
  });
});

describe('checkPngStructure', () => {
  const good = png(16, 16);

  it.each([
    ['an empty buffer', Buffer.alloc(0)],
    [
      'a JPEG named .png',
      Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46, 0x49, 0x46]),
    ],
    ['a GIF', Buffer.from('GIF89a\x01\x00\x01\x00', 'latin1')],
    ['an SVG', Buffer.from('<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>')],
    ['an HTML page', HTML],
  ])('refuses %s: no PNG signature', (_label, buf) => {
    expect(() => checkPngStructure(buf)).toThrow(/not a PNG file/);
  });

  it.each([
    ['the signature only', PNG_SIGNATURE],
    ['a cut in the IHDR', good.subarray(0, 20)],
    ['a cut in the image data', good.subarray(0, good.length - 20)],
    ['a missing IEND', good.subarray(0, good.length - 12)],
    ['a cut in the IEND', good.subarray(0, good.length - 3)],
  ])('refuses a truncated file: %s', (_label, buf) => {
    expect(() => checkPngStructure(buf)).toThrow(/truncated/);
  });

  it('refuses a wrong CRC', () => {
    const broken = Buffer.from(good);
    // A byte inside the IDAT data: 8 (signature) + 25 (IHDR) + 8 (IDAT length and type).
    broken[8 + 25 + 8] = (broken[8 + 25 + 8] as number) ^ 0xff;
    expect(() => checkPngStructure(broken)).toThrow(/IDAT chunk with a wrong CRC/);
  });

  it('refuses bytes after IEND: a PNG + HTML polyglot', () => {
    expect(() => checkPngStructure(Buffer.concat([good, HTML]))).toThrow(
      /bytes after the IEND chunk/,
    );
  });

  it('refuses a second PNG after the first', () => {
    expect(() => checkPngStructure(Buffer.concat([good, good]))).toThrow(/after the IEND/);
  });

  it.each(['tEXt', 'iTXt', 'zTXt'])('refuses a %s chunk (HTML in a text chunk)', (type) => {
    const file = png(16, 16, { after: [chunk(type, Buffer.concat([Buffer.from('c\0'), HTML]))] });
    expect(() => checkPngStructure(file)).toThrow(/text chunks/);
  });

  it.each(['acTL', 'fcTL', 'fdAT'])('refuses an animated PNG (%s)', (type) => {
    const file = png(16, 16, { before: [chunk(type, Buffer.alloc(8))] });
    expect(() => checkPngStructure(file)).toThrow(/APNG/);
  });

  it('refuses Exif metadata', () => {
    const file = png(16, 16, { before: [chunk('eXIf', Buffer.from('MM\0*'))] });
    expect(() => checkPngStructure(file)).toThrow(/Exif/);
  });

  it('refuses an unknown or private chunk (HTML in a chunk the browser skips)', () => {
    const file = png(16, 16, { after: [chunk('htMl', HTML)] });
    expect(() => checkPngStructure(file)).toThrow(/htMl chunk, which is not accepted/);
  });

  it('refuses a chunk type that is not four ASCII letters', () => {
    const file = png(16, 16, { after: [chunk('<sc>', HTML)] });
    expect(() => checkPngStructure(file)).toThrow(/invalid type/);
  });

  it('refuses a file that does not start with IHDR', () => {
    const file = Buffer.concat([
      PNG_SIGNATURE,
      chunk('sRGB', Buffer.from([0])),
      ihdr(16, 16),
      idat(16, 16),
      chunk('IEND'),
    ]);
    expect(() => checkPngStructure(file)).toThrow(/does not start with an IHDR/);
  });

  it('refuses an IHDR of the wrong length', () => {
    const file = Buffer.concat([PNG_SIGNATURE, chunk('IHDR', Buffer.alloc(14)), chunk('IEND')]);
    expect(() => checkPngStructure(file)).toThrow(/IHDR chunk of the wrong length/);
  });

  it.each([
    ['a zero width', ihdr(0, 16)],
    ['a bit depth RGBA does not have', ihdr(16, 16, 4, 6)],
    ['an unknown color type', ihdr(16, 16, 8, 5)],
  ])('refuses an IHDR with %s', (_label, header) => {
    const file = Buffer.concat([PNG_SIGNATURE, header, idat(16, 16), chunk('IEND')]);
    expect(() => checkPngStructure(file)).toThrow(/invalid/);
  });

  it('refuses a second IHDR', () => {
    expect(() => checkPngStructure(png(16, 16, { before: [ihdr(16, 16)] }))).toThrow(
      /more than one IHDR/,
    );
  });

  it('refuses a file without image data', () => {
    const file = Buffer.concat([PNG_SIGNATURE, ihdr(16, 16), chunk('IEND')]);
    expect(() => checkPngStructure(file)).toThrow(/no image data/);
  });

  it('refuses image data split by another chunk', () => {
    const file = png(16, 16, { after: [chunk('pHYs', Buffer.alloc(9)), idat(16, 16)] });
    expect(() => checkPngStructure(file)).toThrow(/not in one run/);
  });

  it('refuses an IEND with data', () => {
    const file = Buffer.concat([PNG_SIGNATURE, ihdr(16, 16), idat(16, 16), chunk('IEND', HTML)]);
    expect(() => checkPngStructure(file)).toThrow(/IEND chunk with data/);
  });

  it('refuses a palette image without PLTE, and PLTE where the color type forbids it', () => {
    const noPlte = Buffer.concat([PNG_SIGNATURE, ihdr(16, 16, 8, 3), idat(16, 16), chunk('IEND')]);
    expect(() => checkPngStructure(noPlte)).toThrow(/no PLTE/);
    const grey = Buffer.concat([
      PNG_SIGNATURE,
      ihdr(16, 16, 8, 0),
      chunk('PLTE', Buffer.alloc(3)),
      idat(16, 16),
      chunk('IEND'),
    ]);
    expect(() => checkPngStructure(grey)).toThrow(/PLTE chunk its color type forbids/);
  });

  it('refuses an iCCP profile above 64 KiB, and accepts one at the cap', () => {
    const at = png(16, 16, { before: [chunk('iCCP', Buffer.alloc(ICCP_MAX_BYTES))] });
    expect(checkPngStructure(at)).toEqual({ width: 16, height: 16 });
    const over = png(16, 16, { before: [chunk('iCCP', Buffer.alloc(ICCP_MAX_BYTES + 1))] });
    expect(() => checkPngStructure(over)).toThrow(/iCCP chunk larger than 65536 bytes/);
  });

  it.each(['iCCP', 'pHYs', 'sRGB', 'gAMA', 'iDOT', 'tRNS'])('refuses a second %s chunk', (type) => {
    const file = png(16, 16, {
      before: [chunk(type, Buffer.alloc(9)), chunk(type, Buffer.alloc(9))],
    });
    expect(() => checkPngStructure(file)).toThrow(new RegExp(`more than one ${type} chunk`));
  });

  it('refuses a repeated ancillary chunk on both sides of the image data', () => {
    const p = chunk('pHYs', Buffer.alloc(9));
    expect(() => checkPngStructure(png(16, 16, { before: [p], after: [p] }))).toThrow(
      /more than one pHYs chunk/,
    );
  });

  it('accepts a palette image with its PLTE', () => {
    const file = Buffer.concat([
      PNG_SIGNATURE,
      ihdr(16, 16, 8, 3),
      chunk('PLTE', Buffer.alloc(6)),
      chunk('tRNS', Buffer.from([0, 255])),
      idat(16, 16),
      chunk('IEND'),
    ]);
    expect(checkPngStructure(file)).toEqual({ width: 16, height: 16 });
  });
});
