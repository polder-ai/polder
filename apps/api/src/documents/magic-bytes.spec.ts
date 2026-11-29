/**
 * Content sniffing of uploads: PDF by its `%PDF-` prefix, docx and xlsx by a zip central
 * directory that lists a `word/` or `xl/` member, and text (txt, md, html) as UTF-8 without
 * NUL bytes. Every sample is synthetic and built in memory.
 */

import { syntheticFile, syntheticZip } from '../projects/projects.test-utils';

import { contentMatchesExtension, isPdfMagic, isUtf8Text, isZipWithMember } from './magic-bytes';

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
    it.each(['pdf', 'docx', 'xlsx', 'txt', 'md', 'html'] as const)(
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
    ] as const)('refuses %s bytes posted as .%s', (actual, claimed) => {
      expect(contentMatchesExtension(syntheticFile(actual), claimed)).toBe(false);
    });
  });
});
