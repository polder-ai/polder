/**
 * AskService — orchestrates the synchronous /api/ask flow.
 *
 *   1. resolve or create a thread (when threadId is set, ownership is enforced;
 *      when absent, a new thread is auto-created from the question).
 *   2. persist the user message immediately, with the options it was asked with (#458)
 *   2a. if the question asks who the assistant is ("what is your name?", see
 *      common/assistant-intent.ts), answer with the configured name
 *      (`answerCode: 'identity'`, no retrieval, no fusion call) and persist it
 *   2b. in a thread with earlier turns, and with `threads.followupRewrite.enabled`, ask
 *      FollowupRewriteService for a standalone search query (#433); it is the question as
 *      typed on any failure. Steps 3 and 5 (agents, project search, rerank) search with it;
 *      fusion, the stored messages, and the intent checks keep the user's own question
 *   3. fan out the question across the granted agents (parallel); with a
 *      `projectId`, search only that project instead (one `project`
 *      retrieval, no agent; the controller checked ownership). A failed
 *      project search counts as a failed agent: `agentErrors.project`, and
 *      with nothing retrieved the `no_results` answer
 *   4. if no snippets came back, short-circuit with the `no_results`
 *      fallback answer in the configured `language` (answerCode set, so the
 *      web app can show its own text)
 *   5. otherwise call the fusion service to synthesize a cited answer,
 *      passing threadSummary built from prior turns when applicable
 *   5a. append the cut-off note when fusion reports the answer as cut off
 *      (`finishReason: 'length'`, #447), then the coverage note, to the text; not to an
 *      answer that only declines (fusion's `declined`, #519)
 *   5b. name the sources whose hits are missing (#537) in a note after those, also under a
 *      `no_results` answer and one that declines, and in `missingSources`
 *   6. persist the assistant message (with fusion's `uncited` flag) and bump
 *      thread counters; project snippets whose document was deleted while the
 *      answer was being made are left out (ProjectsService.persistLiveSnippets)
 *   6a. an error that ends the answer (fusion unavailable or failed, anything else) is
 *      recorded in the thread as a role `error` row with the stream route's code, as the
 *      chat stream does (#389, #458), and then still thrown; asking the same question again
 *      in that thread replaces the failed turn (ThreadsService.dropFailedTurn) instead of
 *      storing the question twice
 *   6b. the question filters the agents searched with (#479) go into the response and the
 *      stored answer, also on a `no_results` answer
 *   7. assemble AskResponse with full meta (latencies, request id, errors),
 *      plus `uncited: true` when fusion could not link the answer to a source and
 *      `declined: true` when the answer only says the sources do not have it
 *
 * A `no_results` or `identity` answer is the gateway's own and is never uncited.
 */

import { Inject, Injectable, Logger, Optional } from '@nestjs/common';
import type { AnswerCode, AskRequest, AskResponse, Snippet } from '@polder-ai/shared-types';

import {
  answerText,
  cutOffText,
  DEFAULT_LANGUAGE,
  isAnswerText,
  GATEWAY_LANGUAGE,
  type Language,
  missingSourcesText,
} from '../common/answer-texts';
import { type AssistantConfig, DEFAULT_ASSISTANT, GATEWAY_ASSISTANT } from '../common/assistant';
import { readSetting, type SettingSource } from '../common/setting-source';
import { isAssistantIdentityQuestion } from '../common/assistant-intent';
import { isInventoryQuestion } from '../common/inventory-intent';
import { GatewayService } from '../gateway/gateway.service';
import { FollowupRewriteService, REWRITE_MAX_TURNS } from '../fusion/followup-rewrite.service';
import { streamErrorCodeOf } from '../fusion/fusion.client';
import { FusionService } from '../fusion/fusion.service';
import { errorSummary } from '../media/error-summary';
import { ProjectsService } from '../projects/projects.service';
import { RerankService } from '../rerank/rerank.service';
import { storedAsk, ThreadsService } from '../threads/threads.service';

import {
  projectCoverageNote,
  projectSearch,
  rerankTopK,
  snippetsRead,
  sourcesCoverageNote,
} from './project-retrieval';

export const NO_RESULTS_ANSWER_CODE: AnswerCode = 'no_results';
export const IDENTITY_ANSWER_CODE: AnswerCode = 'identity';

export interface AskInvocationContext {
  /** When omitted (e.g. legacy callers / tests), thread persistence is skipped. */
  userId?: string;
  /** True when the caller chose the sources (`picks` or `sources`): each is then waited for. */
  picked?: boolean;
}

@Injectable()
export class AskService {
  private readonly logger = new Logger(AskService.name);

  constructor(
    private readonly gateway: GatewayService,
    private readonly fusion: FusionService,
    private readonly rerank: RerankService,
    private readonly threads: ThreadsService,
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

  async ask(
    req: AskRequest,
    requestId: string,
    ctx: AskInvocationContext = {},
  ): Promise<AskResponse> {
    const start = Date.now();

    let threadId: string | undefined;
    let threadSummary: string | undefined;
    let earlierTurns: { question: string; answer: string }[] = [];
    if (ctx.userId) {
      if (req.threadId) {
        await this.threads.getOwned(ctx.userId, req.threadId);
        threadId = req.threadId;
        // A retry of a failed question replaces that turn instead of storing it twice (#458).
        await this.threads.dropFailedTurn(threadId, req.question);
        threadSummary = await this.threads.buildThreadSummary(threadId, req.question);
        if (this.followupRewrite?.enabled && !isAssistantIdentityQuestion(req.question)) {
          earlierTurns = await this.threads.followupTurns(threadId, REWRITE_MAX_TURNS);
        }
      } else {
        const thread = await this.threads.create(
          ctx.userId,
          this.threads.deriveTitle(req.question),
        );
        threadId = thread.id;
      }
      await this.threads.persistMessage({
        threadId,
        role: 'user',
        content: req.question,
        ask: storedAsk(req),
      });
    }

    try {
      return await this.respond(req, requestId, ctx, start, threadId, threadSummary, earlierTurns);
    } catch (err) {
      // A failed answer is recorded like the stream route does (#458); the error still ends the request.
      if (threadId) await this.recordFailure(threadId, err);
      throw err;
    }
  }

  /** Steps 2a to 7 of the file comment, once the question is stored. */
  private async respond(
    req: AskRequest,
    requestId: string,
    ctx: AskInvocationContext,
    start: number,
    threadId: string | undefined,
    threadSummary: string | undefined,
    earlierTurns: { question: string; answer: string }[],
  ): Promise<AskResponse> {
    if (isAssistantIdentityQuestion(req.question)) {
      const identity = answerText(IDENTITY_ANSWER_CODE, readSetting(this.language), {
        name: readSetting(this.assistant).name,
      });
      if (threadId) {
        await this.threads.persistMessage({ threadId, role: 'assistant', content: identity });
      }
      return {
        ...this.assemble(identity, [], [], {}, {}, 0, requestId, Date.now() - start),
        answerCode: IDENTITY_ANSWER_CODE,
      };
    }

    // Retrieval searches with the standalone query of a follow-up (#433), else the question.
    const searchQuery =
      this.followupRewrite && earlierTurns.length > 0
        ? await this.followupRewrite.searchQuery(req.question, earlierTurns, { requestId })
        : req.question;

    const fan = await this.gateway.fanOut(searchQuery, {
      sources: req.sources,
      ...(ctx.picked && { picked: true }),
      topK: req.topK,
      requestId,
      project:
        req.projectId === undefined
          ? undefined
          : projectSearch(this.projects, ctx.userId, req.projectId, searchQuery, {
              topK: req.topK,
              requestId,
            }),
    });

    const { questionFilters, missing } = fan;
    const missingSources = missing?.map(({ id }) => id);

    if (fan.snippets.length === 0) {
      const language = readSetting(this.language);
      const noResults =
        answerText(NO_RESULTS_ANSWER_CODE, language) + missingSourcesText(language, missing);
      if (threadId) {
        await this.threads.persistMessage({
          threadId,
          role: 'assistant',
          content: noResults,
          questionFilters,
        });
      }
      return {
        ...this.assemble(
          noResults,
          [],
          [],
          fan.latencies,
          fan.errors,
          0,
          requestId,
          Date.now() - start,
        ),
        answerCode: NO_RESULTS_ANSWER_CODE,
        ...(questionFilters && { questionFilters }),
        ...(missingSources && { missingSources }),
      };
    }

    // Re-rank the union of agent snippets so a single coherent model picks
    // the top-K before fusion. On a disabled or unreachable reranker,
    // RerankService returns the input order unchanged, so the chat flow never
    // breaks because the rerank service is degraded.
    const rerankOutcome = await this.rerank.rerank(searchQuery, fan.snippets, {
      requestId,
      topK: rerankTopK(req.projectId, fan.snippets),
    });
    const fusionInputSnippets = rerankOutcome.snippets;

    // A project question about its documents as a whole skips fusion's relevance gate (#455);
    // never All sources. FusionService sends the field only when true.
    const inventory = req.projectId !== undefined && isInventoryQuestion(req.question);
    const { response: fusionRes, fusionLatencyMs } = await this.fusion.synthesize(
      req.question,
      fusionInputSnippets,
      requestId,
      threadSummary,
      inventory,
      ctx.userId,
    );

    // Strictly `true`: a fusion service that predates the flag omits it.
    const uncited = fusionRes.uncited === true;
    const declined = fusionRes.declined === true;
    // What the model read: fusion leaves the lowest-ranked snippets out when its context budget
    // cannot give each a useful excerpt (#381). The note, the sources and the thread use those.
    const read = snippetsRead(fusionInputSnippets, fusionRes.droppedSnippetIds);
    // A project answer that used fewer documents than the project holds says so (#318), and an
    // answer from All sources that rerank or fusion left documents out of (#418).
    // An answer the model stopped at fusion's maxTokens says so first, next to its broken last
    // line (#447).
    const language = readSetting(this.language);
    if (!declined && isAnswerText(fusionRes.answer, language)) {
      const note =
        (await projectCoverageNote(this.projects, req.projectId, read, language)) ??
        sourcesCoverageNote(req.projectId, fan.snippets, read, language);
      if (fusionRes.finishReason === 'length') fusionRes.answer += cutOffText(language);
      if (note !== undefined) fusionRes.answer += note;
    }
    fusionRes.answer += missingSourcesText(language, missing);

    if (threadId) {
      const assistantThreadId = threadId;
      const persist = (snippets: Snippet[]) =>
        this.threads.persistMessage({
          threadId: assistantThreadId,
          role: 'assistant',
          content: fusionRes.answer,
          citations: fusionRes.citations,
          snippets,
          uncited,
          questionFilters,
        });
      await (this.projects && ctx.userId
        ? this.projects.persistLiveSnippets(ctx.userId, read, persist)
        : persist(read));
    }

    const res = this.assemble(
      fusionRes.answer,
      fusionRes.citations ?? [],
      read,
      fan.latencies,
      fan.errors,
      fusionLatencyMs,
      requestId,
      Date.now() - start,
    );
    return {
      ...res,
      ...(uncited && { uncited: true }),
      ...(declined && { declined: true }),
      ...(questionFilters && { questionFilters }),
      ...(missingSources && { missingSources }),
    };
  }

  /** Records in the thread that the answer failed (#389, #458): a role `error` row; never throws. */
  private async recordFailure(threadId: string, err: unknown): Promise<void> {
    try {
      await this.threads.persistMessage({
        threadId,
        role: 'error',
        // The code the stream route gives the same failure.
        content: streamErrorCodeOf(err) ?? 'stream_failed',
      });
    } catch (recordErr) {
      this.logger.warn(`failed to record the failed answer: ${errorSummary(recordErr)}`);
    }
  }

  private assemble(
    answer: string,
    citations: AskResponse['citations'],
    snippets: Snippet[],
    latencies: AskResponse['meta']['agentLatencies'],
    errors: NonNullable<AskResponse['meta']['agentErrors']>,
    fusionLatencyMs: number,
    requestId: string,
    durationMs: number,
  ): AskResponse {
    const meta: AskResponse['meta'] = {
      requestId,
      durationMs,
      agentLatencies: latencies,
      fusionLatencyMs,
    };
    if (errors && Object.keys(errors).length > 0) {
      meta.agentErrors = errors;
    }
    return { answer, citations, snippets, meta };
  }
}
