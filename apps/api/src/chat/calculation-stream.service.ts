/**
 * CalculationStreamService: a calculation over one project's documents (AskRequest.mode
 * `calculate`, #319, ADR 0023) as a stream of StreamEvents for POST /api/chat/stream. Only that
 * route calculates; POST /api/ask refuses the mode (ask.dto.ts).
 *
 * `start` runs before the controller writes any SSE header, so each refusal is a plain JSON
 * error and nothing is stored:
 *
 *   1. 409 `calculation_unavailable` while the agent does not report `calculate: true`
 *      (ProjectsService.calculationAvailable): calculations off, no local model, agent away.
 *      A calculation is never answered as an ordinary question instead.
 *   2. The project's documents (ProjectsService.calculationTargets: the 404s), put in the order
 *      of the period or date in their names when that order is unambiguous
 *      (calculation-order.ts); the agent gets `ordered` and leaves `change` out without it, and
 *      each document's period key (`periods`, never the name) for a question about some
 *      periods (#353).
 *   3. `POST /projects/{pid}/calculate` is sent and its status awaited: the agent's 429
 *      `calculation_busy` (one calculation at a time) becomes 429 `calculation_busy`, its 409,
 *      503 or no answer 409 `calculation_unavailable`. An empty project skips the agent.
 *   4. The thread is resolved or created and the question stored, as the chat does, with its
 *      options (`ask`: the mode and the project, #458), so a retry calculates again.
 *
 * The returned stream then emits `calculation.start`, `calculation.reading` with meta
 * `{done, total}` per `progress` line, `calculation.explaining` once every document is read,
 * the Markdown answer (calculation-answer.ts) as one `token` event, and `done` with the
 * citations, the snippets, the thread and the CalculationSummary (not stored in v1). The answer
 * is stored with its snippets (persistLiveSnippets, so a document deleted meanwhile leaves no
 * snippet).
 *
 * The answer's language (texts, number notation, the agent's explanation) is the saved answer
 * language, else the page's (`AskRequest.language`), else polder.yaml's (answerLanguage).
 *
 * The snippets and the document names pass the guards (#284, ADR 0028), since no fan-out does it
 * here. The figures come from the agent's values and are never redacted, and neither is the
 * number in an excerpt that a figure was read from (guardedSnippets). When the redaction fails,
 * the calculation ends with `stream_failed`.
 *
 * No model sees document text here: the agent reads the values, computes the figures in code
 * and writes at most a short explanation with placeholders for document names.
 *
 * Failures after the start end the stream with one fatal `error` event that names the thread
 * (`threadId`, as the chat does since #318) and no answer: `calculation_busy`,
 * `calculation_time_limit` (the agent's limit, or the gateway's `projects.calculateTimeoutMs`),
 * `calculation_unavailable` (the agent's model did not answer), `stream_failed` (anything
 * else). The message is a fixed English text, never the agent's. The thread records the failure
 * as a message with role `error` and the code as its content (#389), before the stream completes.
 *
 * Cancellation: unsubscribing (the client pressed Stop, or left) aborts the request to the agent,
 * which stops its calculation. Nothing streams before the result, so a cancelled calculation
 * stores no answer (and no failure).
 *
 * Logs carry ids and counts only: never the question, a document name, a value or an excerpt.
 */

import { HttpException, Inject, Injectable, Logger } from '@nestjs/common';
import { Observable } from 'rxjs';
import type {
  AskRequest,
  Citation,
  DoneEvent,
  ErrorEvent,
  Snippet,
  StreamErrorCode,
  StreamEvent,
} from '@polder-ai/shared-types';

import {
  DEFAULT_LANGUAGE,
  GATEWAY_LANGUAGE,
  type Language,
  SAVED_LANGUAGE,
} from '../common/answer-texts';
import { readSetting, type SettingSource } from '../common/setting-source';
import { GuardsService } from '../guards/guards.service';
import {
  type AgentCalculationEvent,
  type AgentCalculationResult,
  ProjectsAgentClient,
  ProjectsAgentHttpError,
  ProjectsAgentUnavailableError,
  ProjectsCalculationBusyError,
  ProjectsCalculationTimeoutError,
} from '../projects/projects.client';
import { projectError } from '../projects/projects.errors';
import { type CalculationTarget, ProjectsService } from '../projects/projects.service';
import { storedAsk, ThreadsService } from '../threads/threads.service';

import { buildCalculationAnswer, type CalculationAnswer } from './calculation-answer';
import { orderByPeriod, periodKey } from './calculation-order';

/** The stream error codes a calculation ends with. */
export type CalculationErrorCode = Extract<
  StreamErrorCode,
  'calculation_busy' | 'calculation_time_limit' | 'calculation_unavailable' | 'stream_failed'
>;

/** The English fallback text of each code (the web app shows its own text for the code). */
const ERROR_MESSAGES: Readonly<Record<CalculationErrorCode, string>> = {
  calculation_busy: 'Another calculation is running. Try again when it is done.',
  calculation_time_limit: 'The calculation took longer than its time limit.',
  calculation_unavailable: 'Calculations are not available right now.',
  stream_failed: 'The calculation failed.',
};

/** The agent's `error` line codes, and what they become. Others are `stream_failed`. */
const AGENT_ERROR_CODES: Readonly<Record<string, CalculationErrorCode>> = {
  time_limit: 'calculation_time_limit',
  model_unavailable: 'calculation_unavailable',
  calculation_unavailable: 'calculation_unavailable',
  calculation_busy: 'calculation_busy',
};

/** The result of a project without documents: no values, without asking the agent. */
const EMPTY_PROJECT_RESULT: AgentCalculationResult = {
  request: null,
  rows: [],
  results: [],
  notes: [],
  currency: null,
  unit: null,
  documentsUsed: 0,
  documentsTotal: 0,
  explanation: null,
  refusal: 'no_values',
};

/** 409 `calculation_unavailable`, before any SSE header. */
export const calculationUnavailable = (): HttpException =>
  projectError(409, 'calculation_unavailable', ERROR_MESSAGES.calculation_unavailable);

/**
 * 429 `calculation_busy`, before any SSE header. An HttpException carries no headers, so the
 * controller sets `Retry-After` from `retryAfterS` (the agent's, when it sent one).
 */
export class CalculationBusyException extends HttpException {
  constructor(readonly retryAfterS?: number) {
    super(
      projectError(429, 'calculation_busy', ERROR_MESSAGES.calculation_busy).getResponse(),
      429,
    );
  }
}

/** A calculation that ended without an answer; `code` says why. */
export class CalculationFailedError extends Error {
  constructor(public readonly code: CalculationErrorCode) {
    super(ERROR_MESSAGES[code]);
    this.name = 'CalculationFailedError';
  }
}

/** A calculation request as the controller hands it over: the project is checked and set. */
export type CalculationRequest = AskRequest & { projectId: string };

export interface CalculationContext {
  /** The caller: whose project is read and whose thread holds the answer. */
  userId?: string;
}

/** What `start` set up, for the stream to finish. */
interface Started {
  userId: string;
  threadId: string;
  targets: CalculationTarget[];
  language: Language;
  /** The agent's events; null for an empty project. */
  events: AsyncGenerator<AgentCalculationEvent> | null;
  abort: AbortController;
  startedAt: number;
}

@Injectable()
export class CalculationStreamService {
  private readonly logger = new Logger(CalculationStreamService.name);

  constructor(
    private readonly projects: ProjectsService,
    private readonly agent: ProjectsAgentClient,
    private readonly threads: ThreadsService,
    /** The platform language: the answer's when none is saved and the page sent none. */
    @Inject(GATEWAY_LANGUAGE) private readonly language: SettingSource<Language> = DEFAULT_LANGUAGE,
    /** The answer language an admin saved, which wins over the page's; read per request. */
    @Inject(SAVED_LANGUAGE)
    private readonly savedLanguage: () => Language | undefined = () => undefined,
    /** The default (the default guards) serves hand-built specs. */
    @Inject(GuardsService) private readonly guards: GuardsService = new GuardsService(),
  ) {}

  /**
   * The language of the answer, its numbers (`0,214` in `nl`) and the agent's explanation: the
   * answer language an admin saved (Administration → Settings, or the setup wizard), else the
   * language of the page that asks (`AskRequest.language`), else the platform `language` of
   * polder.yaml. A fresh installation with a Dutch page so answers in Dutch, as the web app
   * shows a fixed answer of an ordinary question in the page language (by its `answerCode`).
   */
  private answerLanguage(req: CalculationRequest): Language {
    return this.savedLanguage() ?? req.language ?? readSetting(this.language);
  }

  /**
   * Starts the calculation (steps 1 to 4 of the file comment) and resolves to its stream.
   * Throws the HttpExceptions the controller sends as JSON: 409 `calculation_unavailable`,
   * 429 `calculation_busy`, the 404s of the project and the thread.
   */
  async start(
    req: CalculationRequest,
    requestId: string,
    ctx: CalculationContext = {},
  ): Promise<Observable<StreamEvent>> {
    const startedAt = Date.now();
    const userId = ctx.userId;
    if (!userId || !(await this.projects.calculationAvailable())) {
      throw calculationUnavailable();
    }
    const listed = await this.projects.calculationTargets(userId, req.projectId);
    const { targets, ordered } = orderByPeriod(listed);
    const language = this.answerLanguage(req);
    const abort = new AbortController();
    let events: AsyncGenerator<AgentCalculationEvent> | null = null;
    if (targets.length > 0) {
      try {
        events = await this.agent.startCalculation(
          req.projectId,
          {
            question: req.question,
            language,
            documentIds: targets.map((t) => t.id),
            ordered,
            periods: targets.map((t) => periodKey(t.name)),
          },
          { requestId, signal: abort.signal },
        );
      } catch (err) {
        this.logger.warn({
          msg: 'calculation refused',
          requestId,
          projectId: req.projectId,
          error: err instanceof Error ? err.name : 'unknown',
        });
        throw refusalOf(err);
      }
    }
    let threadId: string;
    try {
      threadId = await this.prepareThread(userId, req);
    } catch (err) {
      abort.abort();
      throw err;
    }
    return this.stream(req, requestId, {
      userId,
      threadId,
      targets,
      language,
      events,
      abort,
      startedAt,
    });
  }

  /** The started calculation as SSE events; unsubscribing aborts the agent's calculation. */
  private stream(
    req: CalculationRequest,
    requestId: string,
    started: Started,
  ): Observable<StreamEvent> {
    return new Observable<StreamEvent>((subscriber) => {
      const { abort, threadId } = started;
      this.run(req, requestId, started, (evt) => {
        if (!abort.signal.aborted) subscriber.next(evt);
      })
        .catch(async (err: unknown) => {
          if (abort.signal.aborted) return;
          const code = err instanceof CalculationFailedError ? err.code : 'stream_failed';
          if (!(err instanceof CalculationFailedError)) {
            this.logger.warn({
              msg: 'calculation failed',
              requestId,
              error: err instanceof Error ? err.name : 'unknown',
            });
          }
          const ending: ErrorEvent = {
            type: 'error',
            source: 'fatal',
            code,
            message: ERROR_MESSAGES[code],
            threadId,
          };
          subscriber.next(ending);
          await this.recordFailure(threadId, code);
        })
        .finally(() => subscriber.complete());
      return () => abort.abort();
    });
  }

  private async run(
    req: CalculationRequest,
    requestId: string,
    started: Started,
    emit: (evt: StreamEvent) => void,
  ): Promise<void> {
    const { userId, threadId, targets, language, abort, startedAt } = started;
    const signal = abort.signal;
    emit({ type: 'phase', phase: 'calculation.start', meta: {} });

    const projectId = req.projectId;
    // An empty project has nothing to read: the agent was not asked.
    const result =
      started.events === null
        ? EMPTY_PROJECT_RESULT
        : await this.collect(started.events, requestId, projectId, signal, emit);
    if (signal.aborted) return;
    const agentLatencyMs = Date.now() - startedAt;

    // The answer text names documents, so their names are guarded before it is written.
    const named = targets.map((t) => ({
      ...t,
      name: this.guards.applyToName(t.name, { requestId }),
    }));
    const answer = buildCalculationAnswer(result, named, projectId, language);
    const snippets = this.guardedSnippets(answer, requestId);
    emit({ type: 'token', text: answer.text });
    const messageId = await this.persistAnswer(
      userId,
      threadId,
      answer.text,
      answer.citations,
      snippets,
    );
    this.logger.log({
      msg: 'calculation answered',
      requestId,
      projectId,
      documents: answer.summary.documentsTotal,
      used: answer.summary.documentsUsed,
      refusal: answer.summary.refusal ?? null,
      durationMs: Date.now() - startedAt,
    });
    const done: DoneEvent = {
      type: 'done',
      citations: answer.citations,
      snippets,
      meta: {
        requestId,
        durationMs: Date.now() - startedAt,
        agentLatencies: { project: agentLatencyMs },
        fusionLatencyMs: 0,
      },
      calculation: answer.summary,
    };
    if (messageId) done.thread = { threadId, messageId };
    emit(done);
  }

  /**
   * The answer's snippets after the guards. Each keeps the number its figure was read from, also
   * when that has the form of a phone number: the answer shows it in the table next to it.
   */
  private guardedSnippets(answer: CalculationAnswer, requestId: string): Snippet[] {
    const figures = new Map(answer.summary.rows.map((row) => [row.snippetId, row.value]));
    return answer.snippets.flatMap((snippet) =>
      this.guards.apply([snippet], { requestId, figure: figures.get(snippet.id) }),
    );
  }

  /** The agent's result, emitting the reading progress on the way. */
  private async collect(
    events: AsyncGenerator<AgentCalculationEvent>,
    requestId: string,
    projectId: string,
    signal: AbortSignal,
    emit: (evt: StreamEvent) => void,
  ): Promise<AgentCalculationResult> {
    let explaining = false;
    const explain = (): void => {
      if (explaining) return;
      explaining = true;
      emit({ type: 'phase', phase: 'calculation.explaining', meta: {} });
    };
    try {
      for await (const evt of events) {
        switch (evt.type) {
          case 'request':
            break;
          case 'progress':
            emit({
              type: 'phase',
              phase: 'calculation.reading',
              meta: { done: evt.done, total: evt.total },
            });
            if (evt.done === evt.total) explain();
            break;
          case 'result':
            explain();
            return evt.result;
          case 'error':
            this.logger.warn({ msg: 'calculation failed on the agent', requestId, code: evt.code });
            throw new CalculationFailedError(AGENT_ERROR_CODES[evt.code] ?? 'stream_failed');
        }
      }
    } catch (err) {
      if (err instanceof CalculationFailedError || signal.aborted) throw err;
      const code = errorCodeOf(err);
      this.logger.warn({
        msg: 'calculation failed',
        requestId,
        projectId,
        code,
        error: err instanceof Error ? err.name : 'unknown',
      });
      throw new CalculationFailedError(code);
    }
    if (!signal.aborted) {
      this.logger.warn({ msg: 'calculation ended without a result', requestId });
    }
    throw new CalculationFailedError('stream_failed');
  }

  /** The thread of the question, with the question stored; as the chat stream does it. */
  private async prepareThread(userId: string, req: CalculationRequest): Promise<string> {
    let threadId: string;
    if (req.threadId) {
      await this.threads.getOwned(userId, req.threadId);
      threadId = req.threadId;
      // A retry of a failed question replaces that turn instead of storing it twice (#458).
      await this.threads.dropFailedTurn(threadId, req.question);
    } else {
      threadId = (await this.threads.create(userId, this.threads.deriveTitle(req.question))).id;
    }
    await this.threads.persistMessage({
      threadId,
      role: 'user',
      content: req.question,
      ask: storedAsk(req),
    });
    return threadId;
  }

  /** Records in the thread that the calculation failed with `code` (#389); never throws. */
  private async recordFailure(threadId: string, code: CalculationErrorCode): Promise<void> {
    try {
      await this.threads.persistMessage({ threadId, role: 'error', content: code });
    } catch (err) {
      this.logger.warn({
        msg: 'failed to record the failed calculation',
        threadId,
        error: err instanceof Error ? err.name : 'unknown',
      });
    }
  }

  /** Stores the answer without the snippets of documents deleted meanwhile; its id, or undefined. */
  private async persistAnswer(
    userId: string,
    threadId: string,
    content: string,
    citations: Citation[],
    snippets: Snippet[],
  ): Promise<string | undefined> {
    try {
      const row = await this.projects.persistLiveSnippets(userId, [...snippets], (kept) =>
        this.threads.persistMessage({
          threadId,
          role: 'assistant',
          content,
          citations,
          snippets: kept,
        }),
      );
      return row.id;
    } catch (err) {
      this.logger.warn({
        msg: 'failed to store the calculation answer',
        threadId,
        error: err instanceof Error ? err.name : 'unknown',
      });
      return undefined;
    }
  }
}

/** The JSON refusal of an agent call that did not start: 429 busy, else 409 unavailable. */
function refusalOf(err: unknown): unknown {
  if (err instanceof ProjectsCalculationBusyError) {
    return new CalculationBusyException(err.retryAfterS);
  }
  if (
    err instanceof ProjectsAgentUnavailableError ||
    err instanceof ProjectsCalculationTimeoutError ||
    (err instanceof ProjectsAgentHttpError && err.status === 409)
  ) {
    return calculationUnavailable();
  }
  // A 404 (the agent lost the project) or a broken answer: the generic 5xx of the filter.
  return err;
}

/** The stream error code of a failed agent call. */
function errorCodeOf(err: unknown): CalculationErrorCode {
  if (err instanceof ProjectsCalculationBusyError) return 'calculation_busy';
  if (err instanceof ProjectsCalculationTimeoutError) return 'calculation_time_limit';
  if (err instanceof ProjectsAgentUnavailableError) return 'calculation_unavailable';
  return 'stream_failed';
}
