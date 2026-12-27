/**
 * Unit tests for dropRepeats (#531): which snippets count as the same, and what is never dropped.
 */

import type { Snippet } from '@polder-ai/shared-types';

import { dropRepeats } from './repeats';

function hit(id: string, title: string, text: string, source = 'filesystem'): Snippet {
  return {
    id,
    source,
    title,
    url: `https://example.com/${id}`,
    score: 1,
    text,
    metadata: {},
  };
}

const image = (id: string) => ({ id, url: `/api/media/filesystem/${id}` });

const ids = (snippets: Snippet[]): string[] => snippets.map((s) => s.id);
const TEXT = 'The notice period is one month.';

describe('dropRepeats', () => {
  it('keeps the best-ranked copy of the same text and title across file types', () => {
    const out = dropRepeats([
      hit('pdf', 'Leave policy.pdf', TEXT),
      hit('other', 'Expenses.md', 'Meals are 20 euro a day.'),
      hit('docx', 'Leave policy.DOCX', TEXT),
      hit('page', 'leave policy', TEXT, 'confluence'),
    ]);
    expect(ids(out.kept)).toEqual(['pdf', 'other']);
    expect(out.repeats).toEqual([
      { id: 'docx', keptId: 'pdf' },
      { id: 'page', keptId: 'pdf' },
    ]);
  });

  it('ignores white space, the Unicode form, and case in the title', () => {
    const out = dropRepeats([
      hit('a', 'Caf\u00e9  rules', 'Caf\u00e9 opens\nat 8.'),
      hit('b', ' cafe\u0301 Rules ', '  Cafe\u0301   opens at 8. '),
    ]);
    expect(ids(out.kept)).toEqual(['a']);
  });

  it.each([
    ['a number in the text', 'Invoice', 'Total: 1.250,00 euro', 'Invoice', 'Total: 1.350,00 euro'],
    ['a date in the text', 'Contract', 'Ends 2025-01-31', 'Contract', 'Ends 2026-01-31'],
    ['a number in the title', 'INV-2025-017.pdf', TEXT, 'INV-2025-018.pdf', TEXT],
    ['a number after a dot', 'Release 1.2', TEXT, 'Release 1.3', TEXT],
    ['punctuation', 'Policy', 'Not allowed.', 'Policy', 'Not allowed?'],
    ['case in the text', 'Datasheet', 'Output: 5 mW', 'Datasheet', 'Output: 5 MW'],
    ['a name after a dot', 'Contract J.Jansen', TEXT, 'Contract J.Bakker', TEXT],
    ['a letter version', 'Release 1.2b', TEXT, 'Release 1.3b', TEXT],
    ['a release candidate', 'Spec v2.0rc1', TEXT, 'Spec v2.1rc1', TEXT],
    ['a quarter', 'Invoice 2025.Q1', TEXT, 'Invoice 2025.Q2', TEXT],
  ])('keeps both when they differ in %s', (_what, titleA, textA, titleB, textB) => {
    const out = dropRepeats([hit('a', titleA, textA), hit('b', titleB, textB)]);
    expect(ids(out.kept)).toEqual(['a', 'b']);
    expect(out.repeats).toEqual([]);
  });

  it.each<[string, Partial<Snippet>, Partial<Snippet>]>([
    [
      'the day of the last change',
      { metadata: { modified_at: '2024-01-01' } },
      { metadata: { modified_at: '2025-01-01' } },
    ],
    [
      'the day it was made',
      { metadata: { modified_at: '2025-01-01', created_at: '2024-01-01' } },
      { metadata: { modified_at: '2025-01-01', created_at: '2025-01-01' } },
    ],
    [
      'a number in the folder',
      { metadata: { path: '2024/Contract.docx' } },
      { metadata: { path: '2025/Contract.docx' } },
    ],
    ['an image the better one lacks', {}, { images: [image('x')] }],
    ['one of its images', { images: [image('x')] }, { images: [image('x'), image('y')] }],
  ])('keeps both when they differ in %s', (_what, first, second) => {
    const a = { ...hit('a', 'Contract.docx', TEXT), ...first };
    const b = { ...hit('b', 'Contract.docx', TEXT), ...second };
    expect(ids(dropRepeats([a, b]).kept)).toEqual(['a', 'b']);
  });

  it.each<[string, Partial<Snippet>, Partial<Snippet>]>([
    ['only one has a day', { metadata: { modified_at: '2024-01-01' } }, {}],
    [
      'their folders have the same numbers',
      { metadata: { path: '2024/legal/Contract.docx' } },
      { metadata: { path: '2024\\archive\\Contract.docx' } },
    ],
    [
      'the better one has the images',
      { images: [image('x'), image('y')] },
      { images: [image('y')] },
    ],
  ])('drops the second when %s', (_what, first, second) => {
    const a = { ...hit('a', 'Contract.docx', TEXT), ...first };
    const b = { ...hit('b', 'Contract.docx', TEXT), ...second };
    expect(dropRepeats([a, b]).repeats).toEqual([{ id: 'b', keptId: 'a' }]);
  });

  it('compares a snippet with every copy that stayed', () => {
    const from = (id: string, day: string): Snippet => ({
      ...hit(id, 'Contract', TEXT),
      metadata: { modified_at: day },
    });
    const out = dropRepeats([
      from('a', '2024-01-01'),
      from('b', '2025-01-01'),
      from('c', '2025-01-01'),
    ]);
    expect(out.repeats).toEqual([{ id: 'c', keptId: 'b' }]);
  });

  it('keeps the same text under another title', () => {
    const out = dropRepeats([hit('a', 'Policy NL', TEXT), hit('b', 'Policy BE', TEXT)]);
    expect(ids(out.kept)).toEqual(['a', 'b']);
  });

  it.each(['project', 'conversation', 'incognito'])(
    'never drops a %s snippet, nor another one as its repeat',
    (source) => {
      const own = (id: string): Snippet => hit(id, 'Policy', TEXT, source);
      const out = dropRepeats([own('o1'), hit('a', 'Policy', TEXT), own('o2')]);
      expect(ids(out.kept)).toEqual(['o1', 'a', 'o2']);
      expect(out.repeats).toEqual([]);
    },
  );
});
