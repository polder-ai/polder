/**
 * Semantic relevance gate for threadSummary injection.
 *
 * When `threads.followupRelevanceThreshold > 0`, this service runs the
 * threadSummary through the rerank service (cross-encoder) against the
 * current question and drops the summary if the score falls below the
 * threshold. Prevents off-topic follow-up questions from being biased by
 * the previous turn ("which language does the web stack use?" followed by
 * "what is the weather like?" should not have the web stack context bleed
 * into fusion).
 *
 * Resilient by design: rerank service down, threshold=0, or an empty
 * summary all yield "pass through unchanged". The chat flow is never
 * blocked by this layer.
 */

import { Inject, Injectable, Logger, Optional } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import type { PolderConfig } from '../config/configuration';
import { errorSummary } from '../media/error-summary';
import { RerankClient } from '../rerank/rerank.client';

@Injectable()
export class ThreadRelevanceService {
  private readonly logger = new Logger(ThreadRelevanceService.name);

  constructor(
    private readonly cfg: ConfigService,
    // Optional: when rerank.enabled=false at boot the RerankClient is not
    // wired; we degrade silently and always pass the summary through.
    @Optional() @Inject(RerankClient) private readonly rerank?: RerankClient,
  ) {}

  /**
   * Returns the threadSummary unchanged when relevant, or `undefined` to
   * signal "drop the summary before sending to fusion". Errors are
   * swallowed: any exception returns the original summary so the chat
   * flow keeps working when the rerank service is degraded.
   */
  async filter(
    question: string,
    threadSummary: string | undefined,
    requestId?: string,
  ): Promise<string | undefined> {
    if (!threadSummary || threadSummary.trim().length === 0) {
      return threadSummary;
    }
    const threshold =
      this.cfg.get<PolderConfig['threads']>('threads')?.followupRelevanceThreshold ?? 0;
    if (threshold <= 0) return threadSummary;
    if (!this.rerank) return threadSummary;

    try {
      const response = await this.rerank.rerank(
        {
          query: question,
          documents: [{ id: 'thread-summary', text: threadSummary }],
          topK: 1,
        },
        requestId,
      );
      const top = response.ranked[0];
      if (!top) return threadSummary;
      if (top.score < threshold) {
        this.logger.log(
          `dropped threadSummary — relevance ${top.score.toFixed(3)} < threshold ${threshold}`,
        );
        return undefined;
      }
      return threadSummary;
    } catch (err) {
      this.logger.warn(`relevance check failed (${errorSummary(err)}); keeping threadSummary`);
      return threadSummary;
    }
  }
}
