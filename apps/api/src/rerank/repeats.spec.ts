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

  it('ignores case, white space and the Unicode form', () => {
    const out = dropRepeats([
      hit('a', 'Caf\u00e9  rules', 'Caf\u00e9 opens\nat 8.'),
      hit('b', ' cafe\u0301 Rules ', '  CAFE\u0301   opens at 8. '),
    ]);
    expect(ids(out.kept)).toEqual(['a']);
  });

  it.each([
    ['a number in the text', 'Invoice', 'Total: 1.250,00 euro', 'Invoice', 'Total: 1.350,00 euro'],
    ['a date in the text', 'Contract', 'Ends 2025-01-31', 'Contract', 'Ends 2026-01-31'],
    ['a number in the title', 'INV-2025-017.pdf', TEXT, 'INV-2025-018.pdf', TEXT],
    ['a number after a dot', 'Release 1.2', TEXT, 'Release 1.3', TEXT],
    ['punctuation', 'Policy', 'Not allowed.', 'Policy', 'Not allowed?'],
  ])('keeps both when they differ in %s', (_what, titleA, textA, titleB, textB) => {
    const out = dropRepeats([hit('a', titleA, textA), hit('b', titleB, textB)]);
    expect(ids(out.kept)).toEqual(['a', 'b']);
    expect(out.repeats).toEqual([]);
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
