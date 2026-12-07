/**
 * Content sniffing of uploads: PDF by its `%PDF-` prefix, docx and xlsx by a zip central
 * directory that lists a `word/` or `xl/` member, legacy doc and xls by a Compound File whose
 * directory lists a `WordDocument` or `Workbook`/`Book` stream, and text (txt, md, html) as UTF-8 without
 * NUL bytes. Every sample is synthetic and built in memory.
 */

import { syntheticCfb, syntheticFile, syntheticZip } from '../projects/projects.test-utils';

import {
  contentMatchesExtension,
  isCfbWithStream,
  isPdfMagic,
  isUtf8Text,
  isZipWithMember,
} from './magic-bytes';

describe('magic bytes', () => {
  it('isPdfMagic: the %PDF- prefix only', () => {
    expect(isPdfMagic(Buffer.from('%PDF-1.4'))).toBe(true);
    expect(isPdfMagic(Buffer.from(' %PDF-1.4'))).toBe(false);
    expect(isPdfMagic(Buffer.from('%PD'))).toBe(false);
  });

  describe('isZipWithMember', () => {
    it('finds a member by its name prefix in the central directory', () => {
      const docx = syntheticFile('docx');
      expect(isZipWithMember(docx, 'word/')).toBe(true);
      expect(isZipWithMember(docx, 'xl/')).toBe(false);
      expect(isZipWithMember(syntheticFile('xlsx'), 'xl/')).toBe(true);
    });

    it('finds the end record behind an archive comment', () => {
      expect(isZipWithMember(syntheticZip(['word/document.xml'], 'a comment'), 'word/')).toBe(true);
    });

    it('is false for a zip without the member, a bare zip header, a truncated directory, and non-zips', () => {
      expect(isZipWithMember(syntheticZip(['notes.txt']), 'word/')).toBe(false);
      expect(isZipWithMember(Buffer.from('PK\x03\x04', 'latin1'), 'word/')).toBe(false);
      const zip = syntheticZip(['word/document.xml']);
      // Point the directory offset past the end record.
      const broken = Buffer.from(zip);
      broken.writeUInt32LE(zip.length, zip.length - 22 + 16);
      expect(isZipWithMember(broken, 'word/')).toBe(false);
      expect(isZipWithMember(Buffer.from('%PDF-1.7 word/'), 'word/')).toBe(false);
      expect(isZipWithMember(Buffer.alloc(0), 'word/')).toBe(false);
    });

    it('does not take a member name inside file data for a directory entry', () => {
      // The local header carries "word/" too, but only the central directory counts.
      const zip = syntheticZip(['word/document.xml']);
      const withoutDirectory = zip.subarray(0, 30 + 'word/document.xml'.length);
      expect(isZipWithMember(withoutDirectory, 'word/')).toBe(false);
    });
  });

  describe('isCfbWithStream', () => {
    const WORD = ['WordDocument'];
    const EXCEL = ['Workbook', 'Book'];
    /** Byte offset of the first directory entry of a synthetic container of 512-byte sectors. */
    const DIRECTORY = 2 * 512;

    it('finds a stream by name, case-insensitively, in 512 and 4096 byte sectors', () => {
      expect(isCfbWithStream(syntheticCfb(['1Table', 'WordDocument']), WORD)).toBe(true);
      expect(isCfbWithStream(syntheticCfb(['WORDDOCUMENT']), WORD)).toBe(true);
      expect(isCfbWithStream(syntheticCfb(['Workbook']), EXCEL)).toBe(true);
      expect(isCfbWithStream(syntheticCfb(['BOOK']), EXCEL)).toBe(true);
      expect(isCfbWithStream(syntheticCfb(['WordDocument'], { sectorShift: 12 }), WORD)).toBe(true);
      expect(isCfbWithStream(syntheticCfb(['Workbook'], { sectorShift: 12 }), EXCEL)).toBe(true);
    });

    it('follows the directory chain over several sectors', () => {
      // Four entries fit in a 512-byte sector: the target is in the third sector.
      const fillers = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h'];
      expect(isCfbWithStream(syntheticCfb([...fillers, 'WordDocument']), WORD)).toBe(true);
      expect(isCfbWithStream(syntheticCfb([...fillers, 'Other']), WORD)).toBe(false);
    });

    it('reads FAT sectors listed in the DIFAT chain', () => {
      // The directory sits in a sector whose FAT entry lives in the 110th FAT sector.
      const big = syntheticCfb(['WordDocument'], { fatSectors: 110, gap: 13952 - 110 - 1 });
      expect(isCfbWithStream(big, WORD)).toBe(true);
    });

    it('refuses a stream of the other kind', () => {
      expect(isCfbWithStream(syntheticCfb(['Workbook']), WORD)).toBe(false);
      expect(isCfbWithStream(syntheticCfb(['WordDocument']), EXCEL)).toBe(false);
      expect(isCfbWithStream(syntheticCfb(['WordDocumentX']), WORD)).toBe(false);
    });

    it('takes only stream entries: a storage of the same name does not count', () => {
      expect(isCfbWithStream(syntheticCfb([{ name: 'WordDocument', type: 1 }]), WORD)).toBe(false);
    });

    it('refuses a truncated header, a bad signature and random bytes', () => {
      const cfb = syntheticCfb(['WordDocument']);
      expect(isCfbWithStream(cfb.subarray(0, 511), WORD)).toBe(false);
      expect(isCfbWithStream(cfb.subarray(0, 512), WORD)).toBe(false);
      expect(isCfbWithStream(cfb.subarray(0, 1024), WORD)).toBe(false);
      const unsigned = Buffer.from(cfb);
      unsigned[0] = 0x00;
      expect(isCfbWithStream(unsigned, WORD)).toBe(false);
      expect(isCfbWithStream(Buffer.alloc(0), WORD)).toBe(false);
      expect(isCfbWithStream(Buffer.alloc(2048, 0x5a), WORD)).toBe(false);
      const noise = Buffer.alloc(4096);
      for (let i = 0; i < noise.length; i += 1) noise[i] = (i * 2654435761) >>> 24;
      expect(isCfbWithStream(noise, WORD)).toBe(false);
    });

    it('refuses a sector shift other than 9 and 12, and a wrong byte order', () => {
      // Consistent layouts of other sector sizes: only the shift makes them unsupported.
      expect(isCfbWithStream(syntheticCfb(['WordDocument'], { sectorShift: 10 }), WORD)).toBe(
        false,
      );
      expect(isCfbWithStream(syntheticCfb(['WordDocument'], { sectorShift: 13 }), WORD)).toBe(
        false,
      );
      for (const shift of [0, 8, 16]) {
        const cfb = syntheticCfb(['WordDocument']);
        cfb.writeUInt16LE(shift, 0x1e);
        expect(isCfbWithStream(cfb, WORD)).toBe(false);
      }
      const swapped = syntheticCfb(['WordDocument']);
      swapped.writeUInt16LE(0xfeff, 0x1c);
      expect(isCfbWithStream(swapped, WORD)).toBe(false);
    });

    it('refuses a directory chain that starts out of range or ends in a marker', () => {
      for (const first of [3, 1000, 0xfffffffa, 0xfffffffc, 0xfffffffd, 0xfffffffe, 0xffffffff]) {
        const cfb = syntheticCfb(['WordDocument']);
        cfb.writeUInt32LE(first, 0x30);
        expect(isCfbWithStream(cfb, WORD)).toBe(false);
      }
    });

    it('refuses a directory chain that leaves the file', () => {
      const cfb = syntheticCfb(['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'WordDocument']);
      // FAT entry of the first directory sector (sector 1) points past the end.
      cfb.writeUInt32LE(0x00ffffff, 512 + 4 * 1);
      expect(isCfbWithStream(cfb, WORD)).toBe(false);
    });

    it('stops at a cyclic FAT chain', () => {
      const cfb = syntheticCfb(['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h', 'Other']);
      // Sector 1 -> 2 -> 3 -> 1, never an end marker.
      cfb.writeUInt32LE(1, 512 + 4 * 3);
      expect(isCfbWithStream(cfb, WORD)).toBe(false);
      // A sector that points at itself.
      const own = syntheticCfb(['WordDocument']);
      own.fill(0, DIRECTORY, DIRECTORY + 128 * 4);
      own.writeUInt32LE(1, 512 + 4 * 1);
      expect(isCfbWithStream(own, WORD)).toBe(false);
    });

    it('refuses a FAT sector that is out of range', () => {
      const cfb = syntheticCfb(['WordDocument']);
      cfb.writeUInt32LE(99, 0x4c);
      expect(isCfbWithStream(cfb, WORD)).toBe(false);
      const none = syntheticCfb(['WordDocument']);
      none.writeUInt32LE(0, 0x2c);
      expect(isCfbWithStream(none, WORD)).toBe(false);
    });

    it('does not trust a bogus name length', () => {
      // The second entry (the stream) starts 128 bytes into the directory.
      const lengthAt = DIRECTORY + 128 + 64;
      const nameLength = 'WordDocument'.length * 2 + 2;
      for (const bogus of [0, 1, nameLength + 1, nameLength - 2, 66, 0xffff]) {
        const cfb = syntheticCfb(['WordDocument']);
        cfb.writeUInt16LE(bogus, lengthAt);
        expect(isCfbWithStream(cfb, WORD)).toBe(false);
      }
      // The terminating NUL counts: here the length cuts off the last character of the name.
      const unterminated = syntheticCfb(['WordDocumentX']);
      unterminated.writeUInt16LE(nameLength, lengthAt);
      expect(isCfbWithStream(unterminated, WORD)).toBe(false);
      // The control: the unmodified length matches.
      const cfb = syntheticCfb(['WordDocument']);
      expect(cfb.readUInt16LE(lengthAt)).toBe(nameLength);
      expect(isCfbWithStream(cfb, WORD)).toBe(true);
    });
  });

  describe('isUtf8Text', () => {
    it('accepts UTF-8 with and without a BOM', () => {
      expect(isUtf8Text(Buffer.from('Grüße, Ærø — 東京', 'utf-8'))).toBe(true);
      expect(isUtf8Text(Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), Buffer.from('x')]))).toBe(
        true,
      );
    });

    it('refuses invalid UTF-8, NUL bytes, UTF-16, and an empty buffer', () => {
      expect(isUtf8Text(Buffer.from([0x66, 0x6f, 0xff, 0x6f]))).toBe(false);
      expect(isUtf8Text(Buffer.from('a\u0000b', 'utf-8'))).toBe(false);
      expect(isUtf8Text(Buffer.from('﻿hello', 'utf16le'))).toBe(false);
      expect(isUtf8Text(Buffer.alloc(0))).toBe(false);
    });
  });

  describe('contentMatchesExtension', () => {
    it.each(['pdf', 'docx', 'xlsx', 'doc', 'xls', 'txt', 'md', 'html'] as const)(
      'accepts a synthetic %s',
      (ext) => {
        expect(contentMatchesExtension(syntheticFile(ext), ext)).toBe(true);
      },
    );

    it.each([
      ['docx', 'txt'],
      ['docx', 'xlsx'],
      ['xlsx', 'docx'],
      ['docx', 'pdf'],
      ['txt', 'pdf'],
      ['html', 'docx'],
      ['xls', 'doc'],
      ['doc', 'xls'],
      ['docx', 'doc'],
      ['xlsx', 'xls'],
      ['txt', 'doc'],
      ['pdf', 'xls'],
      ['doc', 'docx'],
      ['xls', 'txt'],
    ] as const)('refuses %s bytes posted as .%s', (actual, claimed) => {
      expect(contentMatchesExtension(syntheticFile(actual), claimed)).toBe(false);
    });
  });
});
