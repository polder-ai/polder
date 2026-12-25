/**
 * Unit tests for scoreCut, the relative score cut after rerank (#449).
 */

import type { Snippet } from '@polder-ai/shared-types';

import { scoreCut, type ScoreCutOptions } from './score-cut';

function hit(id: string, score: number | undefined, source = 'filesystem'): Snippet {
  return {
    id,
    source,
    title: id,
    url: `https://example.com/${id}`,
    score: 1,
    text: `text-${id}`,
    metadata: score === undefined ? {} : { rerankScore: score },
  };
}

const OFF: ScoreCutOptions = { maxScoreGap: null, minSnippetScore: null, minKept: 1 };
const ids = (snippets: Snippet[]): string[] => snippets.map((s) => s.id);

describe('scoreCut', () => {
  it('returns the ranking itself while both thresholds are null', () => {
    const ranked = [hit('a', 9), hit('b', -9), hit('c', -12)];
    const out = scoreCut(ranked, OFF);
    expect(out.kept).toBe(ranked);
    expect(out.droppedScores).toEqual([]);
  });

  it('drops the snippets more than maxScoreGap below the best score', () => {
    const ranked = [hit('a', 6), hit('b', 2), hit('c', 1.5), hit('d', -3)];
    const out = scoreCut(ranked, { ...OFF, maxScoreGap: 4 });
    // 6 - 4 = 2: b sits on the boundary and stays.
    expect(ids(out.kept)).toEqual(['a', 'b']);
    expect(out.droppedScores).toEqual([1.5, -3]);
    expect(out.bestScore).toBe(6);
  });

  it('measures the gap on negative logits as well', () => {
    const ranked = [hit('a', -4), hit('b', -6), hit('c', -9)];
    expect(ids(scoreCut(ranked, { ...OFF, maxScoreGap: 2.5 }).kept)).toEqual(['a', 'b']);
  });

  it('drops the snippets below minSnippetScore', () => {
    const ranked = [hit('a', 3), hit('b', 0.5), hit('c', -1)];
    expect(ids(scoreCut(ranked, { ...OFF, minSnippetScore: 0 }).kept)).toEqual(['a', 'b']);
  });

  it('always keeps the best snippet, so the relevance gate sees the same best score', () => {
    const ranked = [hit('a', -7), hit('b', -8)];
    const out = scoreCut(ranked, { ...OFF, minSnippetScore: 0 });
    expect(ids(out.kept)).toEqual(['a']);
    expect(out.bestScore).toBe(-7);
  });

  it('keeps the best minKept snippets whatever the thresholds say', () => {
    const ranked = [hit('a', 8), hit('b', 1), hit('c', 0), hit('d', -2)];
    const out = scoreCut(ranked, { maxScoreGap: 1, minSnippetScore: null, minKept: 2 });
    expect(ids(out.kept)).toEqual(['a', 'b']);
  });

  it('picks the best by score, not by position', () => {
    const ranked = [hit('a', 1), hit('b', 9)];
    expect(ids(scoreCut(ranked, { ...OFF, maxScoreGap: 2 }).kept)).toEqual(['b']);
  });

  it('never drops a project snippet or one of the chat’s own files', () => {
    const ranked = [
      hit('a', 9),
      hit('p', -9, 'project'),
      hit('c', -9, 'conversation'),
      hit('f', -9),
    ];
    const out = scoreCut(ranked, { ...OFF, maxScoreGap: 3, minSnippetScore: 0 });
    expect(ids(out.kept)).toEqual(['a', 'p', 'c']);
    expect(out.droppedScores).toEqual([-9]);
  });

  it('changes nothing without rerank scores (rerank fell back)', () => {
    const ranked = [hit('a', undefined), hit('b', undefined)];
    const out = scoreCut(ranked, { ...OFF, maxScoreGap: 0, minSnippetScore: 100 });
    expect(out.kept).toBe(ranked);
    expect(out.bestScore).toBeNull();
  });

  it('keeps a snippet that has no score among scored ones', () => {
    const ranked = [hit('a', 5), hit('b', undefined), hit('c', -5)];
    expect(ids(scoreCut(ranked, { ...OFF, maxScoreGap: 1 }).kept)).toEqual(['a', 'b']);
  });
});
