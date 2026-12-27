/**
 * Tests for sourcesCoverageNote (#418): the note under an answer from All sources, and for
 * snippetsRead and projectCoverageText (#381): the notes count what the model read.
 */

import type { Snippet } from '@polder-ai/shared-types';

import { projectCoverageText, snippetsRead, sourcesCoverageNote } from './project-retrieval';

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

  it('counts documents that look alike after redaction by their key', () => {
    const path = { path: 'X:/share/EMAIL-REMOVED.pdf' };
    const p1 = hit('fs-5-1', '', { metadata: path, documentKey: 'document-1' });
    const p2 = hit('fs-5-2', '', { metadata: path, documentKey: 'document-2' });
    expect(sourcesCoverageNote(undefined, [p1, p2], [p1], 'en')).toBeDefined();
    expect(sourcesCoverageNote(undefined, [p1, p2], [p1, p2], 'en')).toBeUndefined();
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

describe('snippetsRead (#381)', () => {
  it('leaves out the snippets fusion dropped, in order', () => {
    expect(snippetsRead([A1, A2, B, C], ['fs-2-1', 'fs-0-2'])).toEqual([A1, B]);
  });

  it('keeps every snippet when fusion dropped none or predates the field', () => {
    const sent = [A1, B];
    expect(snippetsRead(sent, undefined)).toBe(sent);
    expect(snippetsRead(sent, null)).toBe(sent);
    expect(snippetsRead(sent, [])).toBe(sent);
  });

  it('makes the All sources note count only what the model read', () => {
    const read = snippetsRead([A1, B, C], ['fs-2-1']);
    expect(sourcesCoverageNote(undefined, [A1, B, C], read, 'en')).toBe(
      '\n\nThis answer uses the 2 best-matching documents; more documents were found.',
    );
  });
});

describe('projectCoverageText (#381)', () => {
  const doc = (id: string, documentId: string): Snippet =>
    hit(id, '', { source: 'project', metadata: { projectId: 'p-1', documentId } });
  const read = [doc('prj-0-1', 'd-1'), doc('prj-1-1', 'd-2'), doc('prj-0-2', 'd-1')];

  it('counts the documents of the snippets the model read against the project total', () => {
    expect(projectCoverageText('p-1', read, 13, 'en')).toBe(
      '\n\nThis answer uses 2 of the 13 documents in this project.',
    );
  });

  it('is undefined when every document was read, or without a project, total or snippet', () => {
    expect(projectCoverageText('p-1', read, 2, 'en')).toBeUndefined();
    expect(projectCoverageText(undefined, read, 13, 'en')).toBeUndefined();
    expect(projectCoverageText('p-1', read, undefined, 'en')).toBeUndefined();
    expect(projectCoverageText('p-1', [], 13, 'en')).toBeUndefined();
  });
});
