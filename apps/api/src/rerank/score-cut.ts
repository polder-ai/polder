/**
 * The relative score cut after rerank (#449): drops the snippets whose cross-encoder score is far
 * below the best one of the question, before they reach fusion.
 *
 * The relevance gate `fusion.minRerankScore` looks at the best score only; once that clears,
 * every snippet rerank kept reaches the model, however weak. This cut works per snippet:
 *
 *   - `maxScoreGap`: drop a snippet more than this far below the best score. The default
 *     cross-encoder returns raw logits (unbounded, either sign), so a difference is the measure
 *     that holds anywhere on the scale: a logit difference is a fixed odds ratio. A ratio of two
 *     logits would flip meaning around zero.
 *   - `minSnippetScore`: also drop a snippet below this absolute score.
 *   - `minKept`: the best `minKept` snippets always stay, so the best score fusion's gate reads
 *     does not change.
 *
 * Never dropped: the snippets of a project question (`project`, rerank keeps all of them, see
 * rerankTopK) and the chat's own files (`conversation`, #413), and any snippet without a score.
 * Without a score on any snippet (rerank fell back, `applied: false`) nothing changes. Both
 * thresholds null (the default) returns `ranked` itself.
 */

import type { Snippet } from '@polder-ai/shared-types';

/** Snippet metadata key for the cross-encoder score; read by the fusion relevance gate. */
export const RERANK_SCORE_KEY = 'rerankScore';

export interface ScoreCutOptions {
  /** Largest distance below the best score a snippet may have; null: no relative cut. */
  maxScoreGap: number | null;
  /** Lowest score a snippet may have; null: no absolute cut. */
  minSnippetScore: number | null;
  /** The best this many snippets always stay (at least 1). */
  minKept: number;
}

export interface ScoreCutResult {
  /** The snippets that go on, in the order of `ranked`. */
  kept: Snippet[];
  /** The scores of the dropped snippets, highest first; for the log, never their text. */
  droppedScores: number[];
  /** The best score of the question; null without a score. */
  bestScore: number | null;
}

/** The cross-encoder score of `s`, or undefined when it has none. */
export function rerankScoreOf(s: Snippet): number | undefined {
  const v = s.metadata?.[RERANK_SCORE_KEY];
  return typeof v === 'number' && Number.isFinite(v) ? v : undefined;
}

/** Whether the cut leaves `s` alone whatever its score (a project's or the chat's own file). */
function isProtected(s: Snippet): boolean {
  return s.source === 'project' || s.source === 'conversation';
}

/** Applies the cut to `ranked`, the snippets in rerank order. */
export function scoreCut(ranked: Snippet[], options: ScoreCutOptions): ScoreCutResult {
  const { maxScoreGap, minSnippetScore } = options;
  const scores = ranked.map(rerankScoreOf);
  const scored = scores.filter((v): v is number => v !== undefined);
  const bestScore = scored.length > 0 ? Math.max(...scored) : null;
  if ((maxScoreGap === null && minSnippetScore === null) || bestScore === null) {
    return { kept: ranked, droppedScores: [], bestScore };
  }

  // The best `minKept` by score, whatever order rerank returned them in.
  const minKept = Math.max(1, Math.floor(options.minKept));
  const mustKeep = new Set(
    ranked
      .map((_, i) => i)
      .filter((i) => scores[i] !== undefined)
      .sort((a, b) => (scores[b] as number) - (scores[a] as number))
      .slice(0, minKept),
  );

  const kept: Snippet[] = [];
  const droppedScores: number[] = [];
  ranked.forEach((s, i) => {
    const score = scores[i];
    const tooFar = maxScoreGap !== null && score !== undefined && score < bestScore - maxScoreGap;
    const tooLow = minSnippetScore !== null && score !== undefined && score < minSnippetScore;
    if ((tooFar || tooLow) && !mustKeep.has(i) && !isProtected(s)) {
      droppedScores.push(score as number);
    } else {
      kept.push(s);
    }
  });
  droppedScores.sort((a, b) => b - a);
  return { kept, droppedScores, bestScore };
}
