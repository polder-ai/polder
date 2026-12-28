/**
 * ChatStreamService — orchestrates the streaming /api/chat/stream flow.
 *
 *   1. resolve or create a thread and persist the user message with the options
 *      it was asked with (`ask`, #458); an existing thread without messages
 *      (created before its first question, for example to hold a file) gets its
 *      title from the question, as a new one
 *   2. emit `gateway.start`; if the question asks who the assistant is ("what
 *      is your name?", see common/assistant-intent.ts), emit the configured
 *      name as the answer and a `done` carrying `answerCode: 'identity'`,
 *      persist it and complete: no fan-out, no fusion call
 *   3. fan out the question across the RAG agents in parallel — exactly the
 *      sources the controller resolved against the user's access
 *      (`ctx.sources`) — forwarding each `agent.<source>.fetching` and
 *      `agent.<source>.done|skipped` transition as it happens. With a
 *      `projectId`, search only that project instead (one `project`
 *      retrieval, `agent.project.*` phases, no agent; the controller checked
 *      ownership); a failed project search is a skipped step like a failed
 *      agent. In a thread whose hidden project holds files (#413, ADR 0024),
 *      and for a user with the `documents` feature (`ctx.documents`), that
 *      project is searched too, next to the agents or the project: source
 *      `conversation`, `agent.conversation.*` phases. Rerank orders its hits
 *      but never cuts them; the other sources keep their cut
 *      (`rerank.topKAfterRerank`, none for a project question)
 *      With `picks` (#480) exactly the picked sources are searched, and the chat's
 *      files only when `conversation` is among them.
 *      In a thread with earlier turns, and with `threads.followupRewrite.enabled`, the
 *      setup asks FollowupRewriteService for a standalone search query (#433) once the
 *      question is stored; the searches and rerank use it, or the question as typed when it
 *      gives none. Fusion, the stored messages and the intent checks keep the user's question
 *   4. emit `fusion.start` with the total snippet count
 *   5. if 0 snippets: emit the `no_results` fallback answer (in the
 *      configured `language`) and a `done` carrying
 *      `answerCode: 'no_results'`, persist the assistant message and complete
 *   6. otherwise: open the streaming POST to the fusion service's /synthesize/stream,
 *      emit `fusion.streaming` once, forward each token, accumulate them, then
 *      transform the terminal `done` chunk into a DoneEvent enriched with
 *      full meta + the persisted thread + messageId; fusion's `uncited` flag
 *      is passed on and persisted (never set on the `no_results` answer). An
 *      answer fusion reports as cut off (`finishReason: 'length'`, #447) gets
 *      the cut-off note after its text, before the coverage note; both are
 *      sent as tokens and stored with the answer
 *   7. on any unrecoverable error: emit a fatal `error` event and complete
 *
 * A fusion `error` before any token is a `fusion_error`, or, with the
 * gateway's own text, a `fusion_context_overflow` when the question drew on
 * more text than the model's context holds (#318) or a `fusion_busy` when too
 * many questions wait for the model (#300; also fusion's 429).
 *
 * The question filters the agents searched with (#479) go into the `done` event and are stored
 * with the answer, also with a `no_results`, partial or cancelled one.
 *
 * A source whose hits are missing (an agent that hung, timed out or failed, or the files of the
 * chat when their search failed, #537) is named in a note after the others, sent as a token and
 * stored with the answer, and in `missingSources` of the `done` event; also with a `no_results` answer and one that declines, not with an interrupted one.
 *
 * A stream that ends with an error before any token (`stream_failed` of the
 * fan-out, or of the setup once the question is stored; `fusion_error`,
 * `fusion_context_overflow`, `fusion_busy`, `fusion_unavailable`, which covers the fusion
 * timeout) records the failure in the thread (#389): a
 * message with role `error` whose content is the StreamErrorCode, never the
 * upstream text. The stream completes once that row is stored, so a reload
 * right after the error finds it. The web app shows the failure block on a
 * reload only for that row; a question without an answer and without that row
 * (stopped before the first token, still answering elsewhere, a slow store)
 * shows none. Thread summaries leave these rows out. Asking the same question again in that
 * thread replaces the failed turn (the question and the `error` row) instead of storing the
 * question twice (#458); the calculation stream and POST /api/ask do the same.
 *
 * A fusion failure AFTER tokens arrived (timeout, stalled model, fusion-side
 * exception) is not fatal: the partial answer is persisted with
 * `interrupted: true` and the stream ends with a regular `done` carrying the
 * same flag. Reporting "fusion unavailable" there would be wrong — the model
 * was answering — and made the web app throw away text the user had just read.
 *
 * Cancellation: the returned Observable owns a single AbortController. Its
 * teardown (triggered by SSE client disconnect) calls abort(), which fans
 * out to the agent fetches and the fusion stream. Whatever assistant
 * content was produced up to that point is still persisted, marked
 * `interrupted`, so a reload shows it as a partial answer. A stop before the
 * first token stores nothing: the question stays without an answer, and is not
 * a failure.
 *
 * Every assistant message (final, partial or cancelled) is stored without
 * the project snippets whose document was deleted while the answer was being
 * made (ProjectsService.persistLiveSnippets).
 */

import { Inject, Injectable, Logger, Optional } from '@nestjs/common';
import { Observable } from 'rxjs';
import type {
  AgentSource,
  AskRequest,
  Citation,
  DoneEvent,
  ErrorEvent,
  FusionFinishReason,
  QuestionFilter,
  RetrievalSource,
  Snippet,
  StreamErrorCode,
  StreamEvent,
} from '@polder-ai/shared-types';

import { IDENTITY_ANSWER_CODE, NO_RESULTS_ANSWER_CODE } from '../ask/ask.service';
import {
  afterRerank,
  conversationSearch,
  projectCoverageText,
  projectDocumentTotal,
  projectSearch,
  rerankTopK,
  snippetsRead,
  sourcesCoverageNote,
} from '../ask/project-retrieval';
import {
  answerText,
  cutOffText,
  DEFAULT_LANGUAGE,
  isAnswerText,
  GATEWAY_LANGUAGE,
  type Language,
  missingSourcesText,
} from '../common/answer-texts';
import { pickedAgents, searchesConversation } from '../commands/source-picks';
import { type AssistantConfig, DEFAULT_ASSISTANT, GATEWAY_ASSISTANT } from '../common/assistant';
import { readSetting, type SettingSource } from '../common/setting-source';
import { isAssistantIdentityQuestion } from '../common/assistant-intent';
import { isInventoryQuestion } from '../common/inventory-intent';
import { truncateForLog } from '../common/log-redact';
import { GatewayService, type MissingSource } from '../gateway/gateway.service';
import { FUSION_ERROR_MESSAGES, streamErrorCode, streamErrorCodeOf } from '../fusion/fusion.client';
import { FollowupRewriteService, REWRITE_MAX_TURNS } from '../fusion/followup-rewrite.service';
import { FusionService } from '../fusion/fusion.service';
import { errorSummary } from '../media/error-summary';
import { ProjectsService } from '../projects/projects.service';
import { RerankService } from '../rerank/rerank.service';
import { ThreadRelevanceService } from '../threads/thread-relevance.service';
import { storedAsk, ThreadsService } from '../threads/threads.service';

export interface ChatStreamContext {
  /** When omitted, persistence is skipped (legacy / test path). */
  userId?: string;
  /**
   * The agents the fan-out queries: the controller's
   * AccessPolicyService.resolveSources() result (roles and permissions).
   * Takes precedence over `req.picks` and `req.sources`, which are only the
   * fallback of the legacy / test path.
   */
  sources?: AgentSource[];
  /**
   * True when the user has the `documents` feature: only then are the files of the thread
   * (#413) searched. The controller reads it from the user's EffectiveAccess.
   */
  documents?: boolean;
}

@Injectable()
export class ChatStreamService {
  private readonly logger = new Logger(ChatStreamService.name);

  constructor(
    private readonly gateway: GatewayService,
    private readonly fusion: FusionService,
    private readonly rerank: RerankService,
    private readonly threads: ThreadsService,
    private readonly threadRelevance: ThreadRelevanceService,
    /** Language of the fixed answers, read per request; the default serves hand-built specs. */
    @Inject(GATEWAY_LANGUAGE) private readonly language: SettingSource<Language> = DEFAULT_LANGUAGE,
    /** The assistant for identity answers, read per request; the default serves specs as above. */
    @Inject(GATEWAY_ASSISTANT)
    private readonly assistant: SettingSource<AssistantConfig> = DEFAULT_ASSISTANT,
    /** Project questions (AskRequest.projectId); absent in hand-built specs without projects. */
    @Optional() private readonly projects?: ProjectsService,
    /** Follow-up rewriting (#433); absent in hand-built specs, which then search as typed. */
    @Optional() private readonly followupRewrite?: FollowupRewriteService,
  ) {}

  stream(req: AskRequest, requestId: string, ctx: ChatStreamContext = {}): Observable<StreamEvent> {
    return new Observable<StreamEvent>((subscriber) => {
      const start = Date.now();
      const controller = new AbortController();

      const latencies: Partial<Record<RetrievalSource, number | null>> = {};
      const errors: Partial<Record<RetrievalSource, string>> = {};
      const snippets: Snippet[] = [];
      // Every snippet of the fan-out, before rerank cut them: what the answer could have used.
      let found: Snippet[] = [];
      // The question filters the agents searched with (#479).
      const questionFilters: QuestionFilter[] = [];
      // The agents whose hits the answer lacks (#537).
      const missing: MissingSource[] = [];

      // Accumulator for the assistant tokens — used both to emit the final
      // DoneEvent and to persist the assistant message (full or partial).
      const assistantBuf: string[] = [];

      let cancelled = false;
      let alreadyPersistedAssistant = false;
      let fusionSub: { unsubscribe(): void } | null = null;
      let resolvedThreadId: string | undefined;
      /** True once the question is in the thread: only then can a failure belong to it (#458). */
      let questionStored = false;
      let threadSummary: string | undefined;
      /** What the agents, the project searches and rerank search for (#433). */
      let searchQuery = req.question;
      /** The thread's earlier turns, loaded only when a follow-up may be rewritten (#433). */
      let earlierTurns: { question: string; answer: string }[] = [];
      /** The thread's project when it holds files and the user may search them (#413). */
      let conversationProjectId: string | null = null;

      // An error that ends the stream names the thread the question was stored in: no `done`
      // follows to carry it, and the web app would otherwise not know a new thread (#318).
      const ending = (evt: ErrorEvent): ErrorEvent =>
        resolvedThreadId ? { ...evt, threadId: resolvedThreadId } : evt;

      const persistAssistantOnce = (
        content: string,
        citations: Citation[],
        capturedSnippets: Snippet[],
        interrupted = false,
        uncited = false,
      ): Promise<string | undefined> => {
        if (alreadyPersistedAssistant || !resolvedThreadId) {
          return Promise.resolve(undefined);
        }
        alreadyPersistedAssistant = true;
        const threadId = resolvedThreadId;
        const persist = (snippets: Snippet[]) =>
          this.threads.persistMessage({
            threadId,
            role: 'assistant',
            content,
            citations,
            snippets,
            interrupted,
            uncited,
            questionFilters,
          });
        // A copy: the store can wait for a running project purge, and `snippets` is shared.
        const kept = [...capturedSnippets];
        return (
          this.projects && ctx.userId
            ? this.projects.persistLiveSnippets(ctx.userId, kept, persist)
            : persist(kept)
        )
          .then((row) => row.id)
          .catch((err: unknown) => {
            this.logger.warn(`failed to persist assistant message: ${errorSummary(err)}`);
            return undefined;
          });
      };

      /**
       * Records that the answer failed (#389): a role `error` row with the code only. Null when
       * there is nothing to record (no thread bound, or the answer was already stored).
       */
      const recordFailureOnce = (code: StreamErrorCode): Promise<void> | null => {
        if (alreadyPersistedAssistant || !resolvedThreadId) {
          return null;
        }
        alreadyPersistedAssistant = true;
        return this.threads
          .persistMessage({ threadId: resolvedThreadId, role: 'error', content: code })
          .then(() => undefined)
          .catch((err: unknown) => {
            this.logger.warn(`failed to record the failed answer: ${errorSummary(err)}`);
          });
      };

      /** Completes the stream, after `recorded` settles when a failure is being stored. */
      const completeAfter = (recorded: Promise<void> | null): void => {
        if (recorded === null) {
          subscriber.complete();
        } else {
          void recorded.then(() => subscriber.complete());
        }
      };

      // Async setup: resolve thread + persist user message before kicking
      // off the gateway. Errors here surface as a fatal error event.
      // When no userId is bound (legacy/test path) we skip persistence and
      // dispatch synchronously so existing test harnesses can drive the
      // gateway Subject in the same tick as subscribe().
      const userId = ctx.userId;
      const runSetup = async (): Promise<void> => {
        if (!userId) return;
        if (req.threadId) {
          const thread = await this.threads.getOwned(userId, req.threadId);
          resolvedThreadId = req.threadId;
          // A retry of a failed question replaces that turn instead of storing it twice (#458).
          await this.threads.dropFailedTurn(resolvedThreadId, req.question);
          threadSummary = await this.threads.buildThreadSummary(resolvedThreadId, req.question);
          if (this.followupRewrite?.enabled && !isAssistantIdentityQuestion(req.question)) {
            earlierTurns = await this.threads.followupTurns(resolvedThreadId, REWRITE_MAX_TURNS);
          }
          if (this.projects?.enabled && ctx.documents === true && searchesConversation(req.picks)) {
            conversationProjectId = await this.projects.conversationProjectId(userId, req.threadId);
          }
          // A thread made before its first question (to hold a file) is named by that question.
          if (thread?.messageCount === 0) {
            await this.threads.rename(userId, req.threadId, this.threads.deriveTitle(req.question));
          }
        } else {
          const created = await this.threads.create(userId, this.threads.deriveTitle(req.question));
          resolvedThreadId = created.id;
        }
        await this.threads.persistMessage({
          threadId: resolvedThreadId,
          role: 'user',
          content: req.question,
          ask: storedAsk(req),
        });
        questionStored = true;
        // A follow-up is searched as a standalone query when the model makes one in time (#433).
        if (this.followupRewrite && earlierTurns.length > 0) {
          searchQuery = await this.followupRewrite.searchQuery(req.question, earlierTurns, {
            requestId,
            signal: controller.signal,
          });
        }
      };

      const onSetupReady = (): void => {
        if (cancelled) return;

        // 1) gateway.start
        subscriber.next({ type: 'phase', phase: 'gateway.start', meta: {} });

        // 1a) A question about the assistant itself: answer with its name,
        // without retrieval or fusion.
        if (isAssistantIdentityQuestion(req.question)) {
          const identity = answerText(IDENTITY_ANSWER_CODE, readSetting(this.language), {
            name: readSetting(this.assistant).name,
          });
          subscriber.next({ type: 'token', text: identity });
          void persistAssistantOnce(identity, [], []).then((messageId) => {
            if (cancelled) return;
            const done: DoneEvent = {
              type: 'done',
              citations: [],
              snippets: [],
              meta: this.assembleMeta(requestId, start, latencies, errors, 0),
              answerCode: IDENTITY_ANSWER_CODE,
            };
            if (resolvedThreadId && messageId) {
              done.thread = { threadId: resolvedThreadId, messageId };
            }
            subscriber.next(done);
            subscriber.complete();
          });
          return;
        }

        // 2) Fan out across the granted agents, or search only the project.
        const fanOutSub = this.gateway
          .fanOutObservable(searchQuery, {
            sources: ctx.sources ?? (req.picks ? pickedAgents(req.picks) : req.sources),
            // A source the user asked for is waited for.
            ...((req.picks ?? req.sources) !== undefined && { picked: true }),
            topK: req.topK,
            requestId,
            signal: controller.signal,
            project:
              req.projectId === undefined
                ? undefined
                : projectSearch(this.projects, userId, req.projectId, searchQuery, {
                    topK: req.topK,
                    requestId,
                    signal: controller.signal,
                  }),
            conversation:
              conversationProjectId === null
                ? undefined
                : conversationSearch(this.projects, userId, conversationProjectId, searchQuery, {
                    topK: req.topK,
                    requestId,
                    signal: controller.signal,
                  }),
          })
          .subscribe({
            next: (evt) => {
              const meta: Record<string, string | number> = {};
              if (evt.phase.endsWith('.done')) {
                if (evt.snippets) {
                  snippets.push(...evt.snippets);
                  meta['snippetCount'] = evt.snippets.length;
                }
                if (evt.questionFilter) questionFilters.push(evt.questionFilter);
                if (typeof evt.latencyMs === 'number') {
                  latencies[evt.source] = evt.latencyMs;
                  meta['latencyMs'] = evt.latencyMs;
                }
              } else if (evt.phase.endsWith('.skipped')) {
                latencies[evt.source] = null;
                if (evt.missing) missing.push(evt.missing);
                if (evt.error) {
                  errors[evt.source] = evt.error;
                  meta['reason'] = evt.error;
                }
                if (typeof evt.latencyMs === 'number') {
                  meta['latencyMs'] = evt.latencyMs;
                }
              }
              subscriber.next({ type: 'phase', phase: evt.phase, meta });
            },
            complete: () => {
              if (cancelled) return;
              // 3a) Re-rank the union of fan-out snippets through the
              // cross-encoder rerank service before handing them to
              // fusion. Failures fall back to the raw fan-out order so
              // the chat flow is never blocked by a degraded reranker.
              void this.rerank
                .rerank(searchQuery, snippets, {
                  requestId,
                  signal: controller.signal,
                  topK: rerankTopK(req.projectId, snippets),
                })
                .then((rerankOutcome) => {
                  if (cancelled) return;
                  // Replace the snippets buffer in place so the rest of
                  // the pipeline (fusion call, persistence, DoneEvent
                  // payload) sees the rerankered ordering. The chat's own
                  // files are never cut; the other sources are (#413).
                  const kept = afterRerank(rerankOutcome.snippets, {
                    projectId: req.projectId,
                    applied: rerankOutcome.applied,
                    // The rerank service's own cut (undefined on a hand-built stub).
                    topKAfterRerank: this.rerank.topKAfterRerank,
                  });
                  found = [...snippets];
                  snippets.splice(0, snippets.length, ...kept);

                  // 3b) fusion.start (after rerank so snippetCount reflects
                  // the post-rerank top-K).
                  subscriber.next({
                    type: 'phase',
                    phase: 'fusion.start',
                    meta: { snippetCount: snippets.length },
                  });
                  void runFusion();
                });
            },
            error: (err: unknown) => {
              if (cancelled) return;
              const message = err instanceof Error ? err.message : String(err);
              this.logger.error(`gateway fan-out failed: ${errorSummary(err)}`);
              subscriber.next(
                ending({ type: 'error', source: 'fatal', code: 'stream_failed', message }),
              );
              completeAfter(recordFailureOnce('stream_failed'));
            },
          });

        // Wire teardown to unsubscribe the inner observable so cancellation
        // bubbles down to abort() above.
        subscriber.add(() => {
          fanOutSub.unsubscribe();
        });

        const runFusion = async (): Promise<void> => {
          // 4) Zero-snippets fallback: emit a non-fatal gateway-sourced
          // error first so the web app can show a "no sources reached"
          // treatment, then the fallback answer and a regular done
          // event (with answerCode) so existing flows still complete.
          if (snippets.length === 0) {
            subscriber.next({
              type: 'error',
              source: 'gateway',
              code: 'no_sources_reached',
              message:
                req.projectId === undefined
                  ? 'No sources reached: every agent failed or returned nothing.'
                  : 'No sources reached: the project search failed or returned nothing.',
            });
            const language = readSetting(this.language);
            const noResults =
              answerText(NO_RESULTS_ANSWER_CODE, language) + missingSourcesText(language, missing);
            subscriber.next({ type: 'token', text: noResults });
            void persistAssistantOnce(noResults, [], []).then((messageId) => {
              const done: DoneEvent = {
                type: 'done',
                citations: [],
                snippets: [],
                meta: this.assembleMeta(requestId, start, latencies, errors, 0),
                answerCode: NO_RESULTS_ANSWER_CODE,
              };
              if (questionFilters.length > 0) {
                done.questionFilters = questionFilters;
              }
              if (missing.length > 0) {
                done.missingSources = missing.map(({ id }) => id);
              }
              if (resolvedThreadId && messageId) {
                done.thread = { threadId: resolvedThreadId, messageId };
              }
              subscriber.next(done);
              subscriber.complete();
            });
            return;
          }

          // 5) Open fusion stream.
          let fusionStreamingEmitted = false;
          let citations: Citation[] = [];
          let invalidCitations: string[] | undefined;
          // Set when fusion fails after tokens arrived — see header.
          let interrupted = false;
          // Fusion's `uncited` from its done chunk (strictly true).
          let uncited = false;
          // Fusion's `declined`: the answer only says the sources do not have it (#519).
          let declined = false;
          // Fusion's `droppedSnippetIds` from its done chunk: snippets the model never read (#381).
          let droppedSnippetIds: string[] | undefined;
          // Fusion's `finishReason` from its done chunk: `length` when the answer is cut off (#447).
          let finishReason: FusionFinishReason | undefined;

          // The project's document count is fetched before fusion starts, so the note is ready
          // when the stream ends and nothing awaits at the end (a client that leaves in that
          // window would otherwise have a finished answer saved as interrupted). Which documents
          // the answer drew on is only known then: fusion may leave the lowest-ranked out (#381).
          const projectTotal = await projectDocumentTotal(this.projects, req.projectId);
          // Set when fusion reports an error before any token: there is no answer to annotate.
          let fusionFailed = false;
          // The stored failure of that error (#389); the stream completes once it settles.
          let failureRecorded: Promise<void> | null = null;
          if (cancelled) return;
          const fusionStart = Date.now();

          const finishFusion = (): void => {
            const fusionLatencyMs = Date.now() - fusionStart;
            const language = readSetting(this.language);
            // The snippets the model read: the note, the source list and the thread use those.
            const read = snippetsRead(snippets, droppedSnippetIds);
            // A project answer that used fewer documents than the project holds says so, after
            // the model's text so every citation position stays valid (#318). Under All
            // sources, the note says when rerank or fusion left out documents that were found
            // (#418). Not on an interrupted, failed or empty answer, nor on a decline.
            // An answer the model stopped at fusion's maxTokens says so first, next to its
            // broken last line (#447).
            const isAnswer =
              !interrupted &&
              !fusionFailed &&
              !declined &&
              isAnswerText(assistantBuf.join(''), language);
            const notes: string[] = [];
            if (isAnswer && finishReason === 'length') notes.push(cutOffText(language));
            const coverageNote =
              projectCoverageText(req.projectId, read, projectTotal, language) ??
              sourcesCoverageNote(req.projectId, found, read, language);
            if (isAnswer && coverageNote !== undefined) notes.push(coverageNote);
            if (missing.length > 0 && !interrupted) {
              notes.push(missingSourcesText(language, missing));
            }
            for (const note of notes) {
              assistantBuf.push(note);
              subscriber.next({ type: 'token', text: note });
            }
            const accumulated = assistantBuf.join('');
            // A partial answer has no citations by construction; it is
            // marked interrupted, not uncited.
            const markUncited = uncited && !interrupted;
            void persistAssistantOnce(accumulated, citations, read, interrupted, markUncited).then(
              (messageId) => {
                const done: DoneEvent = {
                  type: 'done',
                  citations,
                  snippets: read,
                  meta: this.assembleMeta(requestId, start, latencies, errors, fusionLatencyMs),
                };
                if (invalidCitations && invalidCitations.length > 0) {
                  done.invalidCitations = invalidCitations;
                }
                if (interrupted) {
                  done.interrupted = true;
                }
                if (markUncited) {
                  done.uncited = true;
                }
                if (questionFilters.length > 0) {
                  done.questionFilters = questionFilters;
                }
                if (missing.length > 0) {
                  done.missingSources = missing.map(({ id }) => id);
                }
                if (resolvedThreadId && messageId) {
                  done.thread = { threadId: resolvedThreadId, messageId };
                }
                subscriber.next(done);
                subscriber.complete();
              },
            );
          };

          // Semantic relevance gate: drops the
          // threadSummary when the cross-encoder considers it
          // off-topic relative to the current question; default
          // threshold 0 keeps existing behavior.
          const filteredSummary = await this.threadRelevance.filter(
            req.question,
            threadSummary,
            requestId,
          );

          // A project question about its documents as a whole skips fusion's relevance gate
          // (#455); never All sources or the chat's own files.
          const inventory = req.projectId !== undefined && isInventoryQuestion(req.question);
          fusionSub = this.fusion
            .synthesizeStream(
              req.question,
              snippets,
              requestId,
              filteredSummary,
              controller.signal,
              inventory,
              userId,
            )
            .subscribe({
              next: (chunk) => {
                if (chunk.type === 'token') {
                  if (!fusionStreamingEmitted) {
                    fusionStreamingEmitted = true;
                    subscriber.next({ type: 'phase', phase: 'fusion.streaming', meta: {} });
                  }
                  if (typeof chunk.text === 'string' && chunk.text.length > 0) {
                    assistantBuf.push(chunk.text);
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
                  const message = chunk.message ?? 'fusion service error';
                  if (assistantBuf.length > 0) {
                    // The fusion service failed mid-answer; it closes the
                    // stream next and `complete` finishes as partial.
                    // The code, not fusion's text: the log never holds upstream text (#397).
                    this.logger.warn(
                      `fusion stream interrupted mid-answer (${truncateForLog(chunk.code ?? 'no code', 64)})`,
                    );
                    interrupted = true;
                  } else {
                    fusionFailed = true;
                    const code = streamErrorCode(chunk.code);
                    subscriber.next(
                      ending({
                        type: 'error',
                        source: 'fusion',
                        code,
                        message: FUSION_ERROR_MESSAGES[code] ?? message,
                      }),
                    );
                    failureRecorded = recordFailureOnce(code);
                  }
                }
              },
              error: (err: unknown) => {
                if (cancelled) return;
                const message = err instanceof Error ? err.message : String(err);
                if (assistantBuf.length > 0) {
                  this.logger.warn(
                    `fusion stream interrupted after ${assistantBuf.length} token chunk(s): ${errorSummary(err)}`,
                  );
                  interrupted = true;
                  finishFusion();
                  return;
                }
                this.logger.warn(`fusion stream failed: ${errorSummary(err)}`);
                // Route fusion connection/HTTP errors through
                // source 'fusion' (the stream ends here). The web app
                // shows a dedicated "fusion service unreachable"
                // treatment for this code. A busy fusion (429) has its own.
                const code = streamErrorCodeOf(err) ?? 'fusion_unavailable';
                subscriber.next(
                  ending({
                    type: 'error',
                    source: 'fusion',
                    code,
                    message: FUSION_ERROR_MESSAGES[code] ?? message,
                  }),
                );
                completeAfter(failureRecorded ?? recordFailureOnce(code));
              },
              complete: () => {
                if (cancelled) return;
                if (fusionFailed) {
                  // As for `fusion_unavailable`: the error event ended the answer, and there is
                  // no answer to store or to finish with a `done` (#318), only its failure (#389).
                  completeAfter(failureRecorded);
                  return;
                }
                finishFusion();
              },
            });
        };
      };

      if (userId) {
        runSetup()
          .then(onSetupReady)
          .catch((err: unknown) => {
            if (cancelled) return;
            const message = err instanceof Error ? err.message : String(err);
            this.logger.warn(`chat-stream setup failed: ${errorSummary(err)}`);
            subscriber.next(
              ending({ type: 'error', source: 'fatal', code: 'stream_failed', message }),
            );
            completeAfter(questionStored ? recordFailureOnce('stream_failed') : null);
          });
      } else {
        onSetupReady();
      }

      // Teardown — fires on client disconnect or upstream completion.
      return () => {
        cancelled = true;
        controller.abort();
        fusionSub?.unsubscribe();
        // Best-effort partial persistence on cancel: only when we have a
        // thread bound and have not yet persisted the assistant message.
        if (resolvedThreadId && !alreadyPersistedAssistant) {
          const partial = assistantBuf.join('');
          if (partial.length > 0) {
            void persistAssistantOnce(partial, [], snippets, true);
          }
        }
      };
    });
  }

  private assembleMeta(
    requestId: string,
    startMs: number,
    latencies: Partial<Record<RetrievalSource, number | null>>,
    errors: Partial<Record<RetrievalSource, string>>,
    fusionLatencyMs: number,
  ): DoneEvent['meta'] {
    const meta: DoneEvent['meta'] = {
      requestId,
      durationMs: Date.now() - startMs,
      agentLatencies: latencies,
      fusionLatencyMs,
    };
    if (Object.keys(errors).length > 0) {
      meta.agentErrors = errors;
    }
    return meta;
  }
}
