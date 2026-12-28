/**
 * RerankService — re-orders a list of snippets according to the cross-encoder
 * scores returned by the rerank service.
 *
 * Behavior:
 *   - When `rerank.enabled` is false → returns snippets unchanged (no HTTP call).
 *   - When the rerank service responds → returns snippets reordered by score
 *     and truncated to the service's `topKAfterRerank` (or the override the
 *     caller passed in).
 *   - When the rerank service throws (timeout / 5xx / connection refused) →
 *     logs a WARN and returns snippets unchanged (raw fan-out fallback). The
 *     fusion call must never fail because the reranker is degraded.
 *
 *   - When the ranking was applied and `rerank.dropRepeatedSnippets` is on → a snippet with
 *     the same text and title as a better-ranked one is dropped (dropRepeats, #531). Without a
 *     caller `topK` the service is asked to rank every snippet, so the next best one takes the
 *     free place before the cut to `topKAfterRerank`. Off by default.
 *
 *   - When the ranking was applied and `rerank.maxScoreGap` or
 *     `rerank.minSnippetScore` is set → also drops the snippets that score far
 *     below the best one (scoreCut, #449). Both are null by default, which
 *     leaves the ranking as the service returned it.
 *
 * The snippets keep every field (only their order/length changes) so all
 * downstream consumers — citations, web app rendering, persistence — keep
 * working without contract changes. A reranked snippet is a copy whose
 * metadata also carries the cross-encoder score as `rerankScore`, which the
 * fusion service's relevance gate (`fusion.minRerankScore`) reads.
 */

import { Inject, Injectable, Logger } from '@nestjs/common';
import type { Snippet } from '@polder-ai/shared-types';

import type { RerankConfig } from '../config/configuration';
import { errorSummary } from '../media/error-summary';

import { RerankClient } from './rerank.client';
import { dropRepeats, rememberRepeat } from './repeats';
import { RERANK_CONFIG } from './rerank.tokens';
import { RERANK_SCORE_KEY, rerankScoreOf, scoreCut } from './score-cut';

export { RERANK_SCORE_KEY } from './score-cut';

export interface RerankInvocationOptions {
  requestId?: string;
  /** Optional override for the configured topKAfterRerank. */
  topK?: number;
  /** Forwarded to the HTTP call so SSE-disconnect cancels the in-flight POST. */
  signal?: AbortSignal;
}

export interface RerankOutcome {
  snippets: Snippet[];
  /** True when the rerank service returned a usable ranking. */
  applied: boolean;
  /** Wall-clock latency in ms; null when rerank was skipped. */
  latencyMs: number | null;
  /**
   * Reason rerank was skipped or fell back, when applicable: a fixed code, or after a failed call
   * the error's errorSummary (its name and a capped message, never upstream text it quotes).
   */
  fallbackReason?: string;
}

@Injectable()
export class RerankService {
  private readonly logger = new Logger(RerankService.name);

  constructor(
    private readonly client: RerankClient,
    @Inject(RERANK_CONFIG) private readonly cfg: RerankConfig,
  ) {}

  /**
   * The cut the rerank service applies when a call passes no `topK`: `rerank.topKAfterRerank`
   * as the gateway loaded it, including the POLDER_RERANK_TOP_K_AFTER_RERANK override (the
   * variable the rerank service reads too). For callers that rerank without a cut and cut part
   * of the result themselves (the files of a chat, #413).
   */
  get topKAfterRerank(): number {
    return this.cfg.topKAfterRerank;
  }

  /**
   * Re-rank `snippets` against `query`. Returns the (possibly reordered)
   * snippets together with metadata describing what happened.
   */
  async rerank(
    query: string,
    snippets: Snippet[],
    options: RerankInvocationOptions = {},
  ): Promise<RerankOutcome> {
    if (!this.cfg.enabled) {
      return { snippets, applied: false, latencyMs: null, fallbackReason: 'disabled' };
    }
    if (snippets.length === 0) {
      return { snippets, applied: false, latencyMs: null, fallbackReason: 'no-snippets' };
    }

    const start = Date.now();
    const dedupe = this.cfg.dropRepeatedSnippets ?? false;
    // Without a topK the service cuts to topKAfterRerank; with repeats to drop, that cut is
    // made here, after them.
    const cutHere = dedupe && options.topK === undefined;
    try {
      const response = await this.client.rerank(
        {
          query,
          documents: snippets.map((s) => ({ id: s.id, text: s.text })),
          topK: cutHere ? snippets.length : options.topK,
        },
        options.requestId,
        options.signal,
      );
      const latencyMs = Date.now() - start;
      // Order matters — the fusion service uses snippet order as a hint
      // for citation indices in the prompt.
      const byId = new Map<string, Snippet>(snippets.map((s) => [s.id, s]));
      const reordered: Snippet[] = [];
      for (const ranked of response.ranked) {
        const snippet = byId.get(ranked.id);
        if (!snippet) continue;
        reordered.push(
          Number.isFinite(ranked.score)
            ? { ...snippet, metadata: { ...snippet.metadata, [RERANK_SCORE_KEY]: ranked.score } }
            : snippet,
        );
      }
      // Defensive: if the reranker dropped every id (mismatched contract),
      // fall back to the original order so fusion still has something to
      // chew on.
      if (reordered.length === 0) {
        this.logger.warn(
          `rerank returned zero matching ids (${response.ranked.length} ranked vs ${snippets.length} input); falling back to raw fan-out`,
        );
        return {
          snippets,
          applied: false,
          latencyMs,
          fallbackReason: 'empty-ranking',
        };
      }
      let ranked = dedupe ? this.withoutRepeats(reordered, byId) : reordered;
      if (cutHere) ranked = ranked.slice(0, this.cfg.topKAfterRerank);
      return { snippets: this.cut(ranked), applied: true, latencyMs };
    } catch (err: unknown) {
      // The summary, never the whole message: it can carry upstream text (#397).
      const reason = errorSummary(err);
      this.logger.warn(`rerank failed (${reason}); falling back to raw fan-out`);
      return {
        snippets,
        applied: false,
        latencyMs: Date.now() - start,
        fallbackReason: reason,
      };
    }
  }

  /**
   * `reordered` without the snippets that repeat a better-ranked one (dropRepeats). `inputs`
   * holds the snippets as the caller passed them, by id: the dropped ones are remembered for
   * the coverage note. Logs only counts, never snippet text, titles or the question.
   */
  private withoutRepeats(reordered: Snippet[], inputs: Map<string, Snippet>): Snippet[] {
    const { kept, repeats } = dropRepeats(reordered);
    for (const { id, keptId } of repeats) {
      const input = inputs.get(id);
      if (input) rememberRepeat(input, keptId);
    }
    if (repeats.length > 0) {
      this.logger.log(`rerank dropped ${repeats.length} repeated snippets of ${reordered.length}`);
    }
    return kept;
  }

  /**
   * `reordered` after the score cut of `rerank.maxScoreGap` and `rerank.minSnippetScore`
   * (scoreCut): unchanged while both are null. Logs only counts and scores, never snippet text
   * or the question: every ranking at debug level (to choose a gap), a cut at info level.
   */
  private cut(reordered: Snippet[]): Snippet[] {
    const scores = reordered.map(rerankScoreOf).filter((v) => v !== undefined);
    this.logger.debug(`rerank scores of ${reordered.length} snippets: ${scores.join(', ')}`);
    const { kept, droppedScores, bestScore } = scoreCut(reordered, {
      maxScoreGap: this.cfg.maxScoreGap ?? null,
      minSnippetScore: this.cfg.minSnippetScore ?? null,
      minKept: this.cfg.minSnippetsKept ?? 1,
    });
    if (droppedScores.length > 0) {
      this.logger.log(
        `rerank score cut dropped ${droppedScores.length} of ${reordered.length} snippets ` +
          `(best ${bestScore}, dropped ${droppedScores.join(', ')})`,
      );
    }
    return kept;
  }
}
