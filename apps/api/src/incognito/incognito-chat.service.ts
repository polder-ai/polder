/**
 * IncognitoChatService — the answer to a question in an incognito session (ADR 0020, #252):
 * the flow of ChatStreamService without any persistence.
 *
 *   1. `gateway.start`
 *   2. fan out to the agents the caller may read (read-only) plus the session's own files
 *      (`agent.incognito.*`, source `incognito`); a follow-up, with
 *      `threads.followupRewrite.enabled`, is searched (and reranked) as the standalone query
 *      FollowupRewriteService makes from the session's in-memory turns (#433), which stores
 *      nothing. With `picks`, which can only be the session's files here (#480), no agent is asked
 *   3. rerank, `fusion.start`, then either the `no_results` answer or the fusion stream, with
 *      the session's in-memory history as the thread summary
 *   4. a `done` with the question filters the agents searched with (#479) and without `thread`:
 *      nothing is stored, and a finished answer is kept only in the session's memory for the
 *      next question (IncognitoService.recordTurn)
 *
 * It injects neither ThreadsService nor ProjectsService: no code path from here can store a
 * thread, a message or a snippet. Cancellation works as in ChatStreamService: unsubscribing
 * aborts the agent calls and the fusion stream; a cancelled or interrupted answer is not kept as
 * history. Nothing is logged about the question or the answer beyond lengths and codes.
 */

import { Inject, Injectable, Logger, Optional } from '@nestjs/common';
import { from, Observable, of, switchMap } from 'rxjs';
import type {
  AgentSource,
  Citation,
  DoneEvent,
  FusionFinishReason,
  IncognitoAskRequest,
  QuestionFilter,
  RetrievalSource,
  Snippet,
  StreamEvent,
} from '@polder-ai/shared-types';

import { NO_RESULTS_ANSWER_CODE } from '../ask/ask.service';
import { snippetsRead } from '../ask/project-retrieval';
import {
  answerText,
  cutOffText,
  DEFAULT_LANGUAGE,
  GATEWAY_LANGUAGE,
  isAnswerText,
  type Language,
} from '../common/answer-texts';
import { readSetting, type SettingSource } from '../common/setting-source';
import { FUSION_ERROR_MESSAGES, streamErrorCode, streamErrorCodeOf } from '../fusion/fusion.client';
import { FollowupRewriteService } from '../fusion/followup-rewrite.service';
import { FusionService } from '../fusion/fusion.service';
import { GatewayService } from '../gateway/gateway.service';
import { RerankService } from '../rerank/rerank.service';

import { IncognitoService } from './incognito.service';

export interface IncognitoStreamContext {
  /** The session (IncognitoService.sessionForQuestion checked that it is the caller's). */
  sessionId: string;
  /** The caller, only to bound the questions of one user at fusion (fusion/user-share.ts). */
  userId?: string;
  /** The agents the caller may read: AccessPolicyService.resolveSources(). */
  sources: AgentSource[] | undefined;
}

@Injectable()
export class IncognitoChatService {
  private readonly logger = new Logger(IncognitoChatService.name);

  constructor(
    private readonly gateway: GatewayService,
    private readonly fusion: FusionService,
    private readonly rerank: RerankService,
    private readonly incognito: IncognitoService,
    @Inject(GATEWAY_LANGUAGE) private readonly language: SettingSource<Language> = DEFAULT_LANGUAGE,
    /** Follow-up rewriting (#433); absent in hand-built specs, which then search as typed. */
    @Optional() private readonly followupRewrite?: FollowupRewriteService,
  ) {}

  stream(
    req: IncognitoAskRequest,
    requestId: string,
    ctx: IncognitoStreamContext,
  ): Observable<StreamEvent> {
    return new Observable<StreamEvent>((subscriber) => {
      const start = Date.now();
      const controller = new AbortController();
      const latencies: Partial<Record<RetrievalSource, number | null>> = {};
      const errors: Partial<Record<RetrievalSource, string>> = {};
      const snippets: Snippet[] = [];
      const questionFilters: QuestionFilter[] = [];
      const answer: string[] = [];
      let cancelled = false;
      let fusionSub: { unsubscribe(): void } | null = null;

      const meta = (fusionLatencyMs: number): DoneEvent['meta'] => {
        const out: DoneEvent['meta'] = {
          requestId,
          durationMs: Date.now() - start,
          agentLatencies: latencies,
          fusionLatencyMs,
        };
        if (Object.keys(errors).length > 0) out.agentErrors = errors;
        return out;
      };

      subscriber.next({ type: 'phase', phase: 'gateway.start', meta: {} });

      // A follow-up is searched as a standalone query when the model makes one in time (#433);
      // the session's turns are only read. Without a rewrite the fan-out starts at once.
      let searchQuery = req.question;
      const turns = this.followupRewrite?.enabled
        ? this.incognito.followupTurns(ctx.sessionId)
        : [];
      const query$: Observable<string> =
        this.followupRewrite && turns.length > 0
          ? from(
              this.followupRewrite.searchQuery(req.question, turns, {
                requestId,
                signal: controller.signal,
              }),
            )
          : of(req.question);

      const fanOutSub = query$
        .pipe(
          switchMap((query) => {
            searchQuery = query;
            return this.gateway.fanOutObservable(query, {
              // The only pick of an incognito question is the session's files: no shared source.
              sources: req.picks === undefined ? ctx.sources : [],
              topK: req.topK,
              requestId,
              signal: controller.signal,
              incognito: () =>
                this.incognito.search(ctx.sessionId, query, req.topK, {
                  requestId,
                  signal: controller.signal,
                }),
            });
          }),
        )
        .subscribe({
          next: (evt) => {
            const m: Record<string, string | number> = {};
            if (evt.phase.endsWith('.done')) {
              if (evt.snippets) {
                snippets.push(...evt.snippets);
                m['snippetCount'] = evt.snippets.length;
              }
              if (evt.questionFilter) questionFilters.push(evt.questionFilter);
              if (typeof evt.latencyMs === 'number') {
                latencies[evt.source] = evt.latencyMs;
                m['latencyMs'] = evt.latencyMs;
              }
            } else if (evt.phase.endsWith('.skipped')) {
              latencies[evt.source] = null;
              if (evt.error) {
                errors[evt.source] = evt.error;
                m['reason'] = evt.error;
              }
              if (typeof evt.latencyMs === 'number') m['latencyMs'] = evt.latencyMs;
            }
            subscriber.next({ type: 'phase', phase: evt.phase, meta: m });
          },
          complete: () => {
            if (cancelled) return;
            void this.rerank
              .rerank(searchQuery, snippets, { requestId, signal: controller.signal })
              .then((outcome) => {
                if (cancelled) return;
                snippets.splice(0, snippets.length, ...outcome.snippets);
                subscriber.next({
                  type: 'phase',
                  phase: 'fusion.start',
                  meta: { snippetCount: snippets.length },
                });
                runFusion();
              });
          },
          error: (err: unknown) => {
            if (cancelled) return;
            this.logger.error(`incognito fan-out failed: ${errorName(err)}`);
            subscriber.next({
              type: 'error',
              source: 'fatal',
              code: 'stream_failed',
              message: 'The question could not be answered.',
            });
            subscriber.complete();
          },
        });

      const runFusion = (): void => {
        if (snippets.length === 0) {
          subscriber.next({
            type: 'error',
            source: 'gateway',
            code: 'no_sources_reached',
            message: 'No sources reached: every agent failed or returned nothing.',
          });
          const text = answerText(NO_RESULTS_ANSWER_CODE, readSetting(this.language));
          subscriber.next({ type: 'token', text });
          this.incognito.recordTurn(ctx.sessionId, req.question, text);
          subscriber.next({
            type: 'done',
            citations: [],
            snippets: [],
            meta: meta(0),
            answerCode: NO_RESULTS_ANSWER_CODE,
            ...(questionFilters.length > 0 && { questionFilters }),
          });
          subscriber.complete();
          return;
        }

        let streaming = false;
        let citations: Citation[] = [];
        let invalidCitations: string[] | undefined;
        let interrupted = false;
        let uncited = false;
        // The answer only says the sources do not have it (#519).
        let declined = false;
        // Snippets fusion left out of the prompt (#381): not in the source list.
        let droppedSnippetIds: string[] | undefined;
        // `length` when fusion's model stopped at its maxTokens (#447).
        let finishReason: FusionFinishReason | undefined;
        let failed = false;
        const fusionStart = Date.now();

        const finish = (): void => {
          // A cut-off answer says so, as in ChatStreamService; the note is part of the answer.
          const language = readSetting(this.language);
          if (
            finishReason === 'length' &&
            !interrupted &&
            !failed &&
            !declined &&
            isAnswerText(answer.join(''), language)
          ) {
            const note = cutOffText(language);
            answer.push(note);
            subscriber.next({ type: 'token', text: note });
          }
          const done: DoneEvent = {
            type: 'done',
            citations,
            snippets: snippetsRead(snippets, droppedSnippetIds),
            meta: meta(Date.now() - fusionStart),
          };
          if (invalidCitations && invalidCitations.length > 0) {
            done.invalidCitations = invalidCitations;
          }
          if (questionFilters.length > 0) done.questionFilters = questionFilters;
          if (interrupted) done.interrupted = true;
          else {
            if (uncited) done.uncited = true;
            this.incognito.recordTurn(ctx.sessionId, req.question, answer.join(''));
          }
          subscriber.next(done);
          subscriber.complete();
        };

        fusionSub = this.fusion
          .synthesizeStream(
            req.question,
            snippets,
            requestId,
            this.incognito.historySummary(ctx.sessionId, req.question),
            controller.signal,
            undefined,
            ctx.userId,
          )
          .subscribe({
            next: (chunk) => {
              if (chunk.type === 'token') {
                if (!streaming) {
                  streaming = true;
                  subscriber.next({ type: 'phase', phase: 'fusion.streaming', meta: {} });
                }
                if (typeof chunk.text === 'string' && chunk.text.length > 0) {
                  answer.push(chunk.text);
                  subscriber.next({ type: 'token', text: chunk.text });
                }
              } else if (chunk.type === 'done') {
                citations = chunk.citations ?? [];
                invalidCitations = chunk.invalidCitations;
                uncited = chunk.uncited === true;
                declined = chunk.declined === true;
                droppedSnippetIds = chunk.droppedSnippetIds;
                finishReason = chunk.finishReason;
              } else if (chunk.type === 'error') {
                if (answer.length > 0) {
                  interrupted = true;
                } else {
                  failed = true;
                  const code = streamErrorCode(chunk.code);
                  subscriber.next({
                    type: 'error',
                    source: 'fusion',
                    code,
                    message: FUSION_ERROR_MESSAGES[code] ?? chunk.message ?? 'fusion service error',
                  });
                }
              }
            },
            error: (err: unknown) => {
              if (cancelled) return;
              if (answer.length > 0) {
                interrupted = true;
                finish();
                return;
              }
              this.logger.warn(`incognito fusion stream failed: ${errorName(err)}`);
              const code = streamErrorCodeOf(err) ?? 'fusion_unavailable';
              subscriber.next({
                type: 'error',
                source: 'fusion',
                code,
                message:
                  FUSION_ERROR_MESSAGES[code] ?? (err instanceof Error ? err.message : String(err)),
              });
              subscriber.complete();
            },
            complete: () => {
              if (cancelled) return;
              if (failed) {
                subscriber.complete();
                return;
              }
              finish();
            },
          });
      };

      return () => {
        cancelled = true;
        controller.abort();
        fanOutSub.unsubscribe();
        fusionSub?.unsubscribe();
      };
    });
  }
}

function errorName(err: unknown): string {
  return err instanceof Error ? err.name : typeof err;
}
