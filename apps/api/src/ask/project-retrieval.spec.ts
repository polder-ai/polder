/** Tests for sourcesCoverageNote (#418): the note under an answer from All sources. */

import type { Snippet } from '@polder-ai/shared-types';

import { sourcesCoverageNote } from './project-retrieval';

function hit(id: string, url: string, over: Partial<Snippet> = {}): Snippet {
  return { id, source: 'filesystem', title: id, url, score: 1, text: 'x', metadata: {}, ...over };
}

const A1 = hit('fs-0-1', 'file:///share/a.pdf');
const A2 = hit('fs-0-2', 'file:///share/a.pdf');
const B = hit('fs-1-1', 'file:///share/b.pdf');
const C = hit('fs-2-1', 'file:///share/c.pdf');

describe('sourcesCoverageNote', () => {
  it('names the documents used when rerank left out a document that was found', () => {
    expect(sourcesCoverageNote(undefined, [A1, A2, B, C], [A1, A2, B], 'en')).toBe(
      '\n\nThis answer uses the 2 best-matching documents; more documents were found.',
    );
    expect(sourcesCoverageNote(undefined, [A1, B], [A1], 'nl')).toBe(
      '\n\nDit antwoord gebruikt het best passende document; er zijn meer documenten gevonden.',
    );
  });

  it('is undefined when the cut left out only more chunks of documents in use', () => {
    expect(sourcesCoverageNote(undefined, [A1, A2, B], [A1, B], 'en')).toBeUndefined();
    expect(sourcesCoverageNote(undefined, [A1, B], [A1, B], 'en')).toBeUndefined();
  });

  it('groups by path, then title, when a snippet has no link', () => {
    const p1 = hit('fs-3-1', '', { metadata: { path: 'X:/share/d.pdf' } });
    const p2 = hit('fs-3-2', '', { metadata: { path: 'X:/share/d.pdf' } });
    expect(sourcesCoverageNote(undefined, [p1, p2], [p1], 'en')).toBeUndefined();
    const t1 = hit('Same title', '');
    const t2 = { ...hit('Other', ''), id: 'fs-4-2' };
    expect(sourcesCoverageNote(undefined, [t1, t2], [t1], 'en')).toBeDefined();
  });

  it('is undefined for a project question, and ignores the chat’s own files', () => {
    expect(sourcesCoverageNote('p-1', [A1, B], [A1], 'en')).toBeUndefined();
    const file = hit('cnv-0-1', '', {
      source: 'conversation',
      metadata: { documentId: 'd-1' },
    });
    const other = { ...file, id: 'cnv-1-1', metadata: { documentId: 'd-2' } };
    expect(sourcesCoverageNote(undefined, [A1, file, other], [A1, file], 'en')).toBeUndefined();
    expect(sourcesCoverageNote(undefined, [file, B], [file], 'en')).toBeUndefined();
  });
});
