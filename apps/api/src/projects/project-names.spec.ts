/**
 * Project names and document display names, per the rules in shared-types: trimmed, no
 * control characters or bidirectional overrides, length by character, and a document's name
 * is only its base name (never a path).
 */

import { PROJECT_DOCUMENT_NAME_MAX_LENGTH, PROJECT_NAME_MAX_LENGTH } from '@polder-ai/shared-types';

import {
  normalizeProjectName,
  projectDocumentDisplayName,
  projectDocumentExtension,
} from './project-names';

describe('project names', () => {
  it('trims and NFC-normalizes a valid name', () => {
    expect(normalizeProjectName('  Fictional audit  ')).toBe('Fictional audit');
    expect(normalizeProjectName('Cafe\u0301')).toBe('Caf\u00e9');
  });

  it('counts characters, not UTF-16 units', () => {
    const emoji = '\u{1F4C1}'.repeat(PROJECT_NAME_MAX_LENGTH);
    expect(normalizeProjectName(emoji)).toBe(emoji);
    expect(normalizeProjectName('a'.repeat(PROJECT_NAME_MAX_LENGTH + 1))).toBeNull();
  });

  it.each([
    ['empty', ''],
    ['blank', '   '],
    ['a control character', 'a\u0007b'],
    ['a line break', 'a\nb'],
    ['a bidirectional override', 'abc\u202Egpj.exe'],
    ['an isolate', 'a\u2066b'],
    ['not a string', 42],
    ['absent', undefined],
  ])('refuses %s', (_why, raw) => {
    expect(normalizeProjectName(raw)).toBeNull();
  });
});

describe('document extension', () => {
  it.each([
    ['report.PDF', 'pdf'],
    ['notes.final.md', 'md'],
    ['folder\\someone\\sheet.xlsx', 'xlsx'],
    ['../../etc/page.html', 'html'],
    ['.txt', 'txt'],
    ['Old Plan.DOC', 'doc'],
    ['legacy.xls', 'xls'],
  ])('%s → %s', (name, ext) => {
    expect(projectDocumentExtension(name)).toBe(ext);
  });

  it.each(['archive.zip', 'old.docm', 'legacy.xlsb', 'README', 'report.pdf.exe', 'dir.pdf/file'])(
    'refuses %s',
    (name) => {
      expect(projectDocumentExtension(name)).toBeNull();
    },
  );
});

describe('document display name', () => {
  it('keeps only the base name', () => {
    expect(projectDocumentDisplayName('../../secret/Plan.pdf', 'pdf')).toBe('Plan.pdf');
    expect(projectDocumentDisplayName('fakepath\\Plan.pdf', 'pdf')).toBe('Plan.pdf');
  });

  it('drops control characters and bidirectional overrides', () => {
    expect(projectDocumentDisplayName('Pl\u0000an\u202E.pdf', 'pdf')).toBe('Plan.pdf');
    expect(projectDocumentDisplayName('a\tb.txt', 'txt')).toBe('ab.txt');
  });

  it('cuts to the maximum length by character', () => {
    const long = `${'\u00e9'.repeat(PROJECT_DOCUMENT_NAME_MAX_LENGTH + 20)}.md`;
    const name = projectDocumentDisplayName(long, 'md');
    expect(Array.from(name)).toHaveLength(PROJECT_DOCUMENT_NAME_MAX_LENGTH);
  });

  it('falls back to document.<ext> when nothing is left', () => {
    expect(projectDocumentDisplayName('\u0001\u0002', 'pdf')).toBe('document.pdf');
    expect(projectDocumentDisplayName('dir/', 'txt')).toBe('document.txt');
  });
});
