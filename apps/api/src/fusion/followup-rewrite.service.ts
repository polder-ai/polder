/**
 * FollowupRewriteService — the search query for a follow-up question (#433).
 *
 * A follow-up such as "and what does that cost?" names no subject, so the agents would search
 * for those few words. With `threads.followupRewrite.enabled`, and only when the question has
 * earlier turns, the gateway first asks fusion's `/rewrite` (one short, schema-constrained call
 * of the local model) for a query that stands on its own. The callers use it for retrieval only:
 * the agents, the project and conversation searches, and rerank. The answer prompt, the thread,
 * and every intent check keep the user's own question.
 *
 * The question as typed is the result whenever there is no better one: the switch is off, there
 * are no earlier turns, fusion is not wired, the model is off or busy, `timeoutMs` passes, the
 * call fails, or the reply is empty, too short to be a query, or looks like markup or code
 * (`usableQuery`). A slow machine therefore waits at most `timeoutMs` for the rewrite.
 *
 * Nothing is stored: the turns come from the caller (a thread's messages, or an incognito
 * session's memory) and the query lives only for the request. The log holds outcomes and
 * lengths, never the question, the turns, or the query (docs/security.md).
 */

import { Inject, Injectable, Logger, Optional } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import type { FollowupRewriteConfig, PolderConfig } from '../config/configuration';
import { errorSummary } from '../media/error-summary';

import { FusionClient, type FusionRewriteTurn } from './fusion.client';

/** At most this many earlier turns go to the model, the most recent ones. */
export const REWRITE_MAX_TURNS = 2;
/** Each earlier question is cut to this many characters. */
export const REWRITE_QUESTION_CHARS = 500;
/** Each earlier answer is cut to this many characters: its start names the subject. */
export const REWRITE_ANSWER_CHARS = 600;
/** The longest query searched; a longer one is cut at a word boundary. */
export const REWRITE_QUERY_MAX_CHARS = 256;

/** Markup, code, links, or a chat role: not a search query. */
const NOT_A_QUERY = /[<>{}[\]`|\\]|:\/\/|^\s*(system|assistant|user)\s*:/i;

/** One earlier turn: the question and the answer it got. */
export type FollowupTurn = FusionRewriteTurn;

export interface RewriteOptions {
  requestId?: string;
  /** Aborts the call (the client went away); the question as typed is then returned. */
  signal?: AbortSignal;
}

const DISABLED: FollowupRewriteConfig = { enabled: false, timeoutMs: 1000 };

@Injectable()
export class FollowupRewriteService {
  private readonly logger = new Logger(FollowupRewriteService.name);

  constructor(
    private readonly cfg: ConfigService,
    // Optional: a hand-built module without fusion leaves rewriting off.
    @Optional() @Inject(FusionClient) private readonly fusion?: FusionClient,
  ) {}

  /** The switch and the timeout, read per request. */
  private settings(): FollowupRewriteConfig {
    return this.cfg.get<PolderConfig['threads']>('threads')?.followupRewrite ?? DISABLED;
  }

  /** True when a follow-up may be rewritten: the caller then loads the earlier turns. */
  get enabled(): boolean {
    return this.fusion !== undefined && this.settings().enabled;
  }

  /**
   * The query to search for `question`: a standalone rewrite when `turns` (oldest first) holds
   * earlier turns and the model gives a usable one in time, else `question` itself.
   */
  async searchQuery(
    question: string,
    turns: readonly FollowupTurn[],
    opts: RewriteOptions = {},
  ): Promise<string> {
    const settings = this.settings();
    if (!settings.enabled || !this.fusion || turns.length === 0) return question;
    const started = Date.now();
    try {
      const raw = await this.fusion.rewrite(
        {
          question: cut(question, 2000),
          turns: turns.slice(-REWRITE_MAX_TURNS).map((t) => ({
            question: cut(t.question, REWRITE_QUESTION_CHARS),
            answer: cut(t.answer, REWRITE_ANSWER_CHARS),
          })),
          timeoutMs: settings.timeoutMs,
        },
        opts.requestId,
        opts.signal,
      );
      const query = usableQuery(raw);
      this.logger.debug(
        `follow-up rewrite ${query === null ? 'unusable' : 'used'} ` +
          `(${Date.now() - started} ms, question ${question.length} chars, ` +
          `query ${query?.length ?? 0} chars)`,
      );
      return query ?? question;
    } catch (err) {
      this.logger.debug(
        `follow-up rewrite skipped after ${Date.now() - started} ms: ${errorSummary(err)}`,
      );
      return question;
    }
  }
}

/** `text` cut to `max` characters. */
function cut(text: string, max: number): string {
  return text.length <= max ? text : text.slice(0, max);
}

/**
 * The model's query as a search string: whitespace collapsed and cut to REWRITE_QUERY_MAX_CHARS
 * at a word boundary. Null when there is none, or when it looks like markup, code, a link, or a
 * chat role rather than a few words to search for.
 */
export function usableQuery(raw: string | null): string | null {
  if (raw === null) return null;
  let query = raw.replace(/\s+/g, ' ').trim();
  if (query.length < 2 || NOT_A_QUERY.test(query)) return null;
  if (query.length > REWRITE_QUERY_MAX_CHARS) {
    const head = query.slice(0, REWRITE_QUERY_MAX_CHARS);
    const space = head.lastIndexOf(' ');
    query = space > 0 ? head.slice(0, space) : head;
  }
  return query;
}
