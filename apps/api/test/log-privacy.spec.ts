/**
 * The gateway never logs a question, an answer or document text, at any level (#397).
 *
 * Each test puts sentinel words into the question, the agents' snippets, the fusion answer and
 * the upstream error replies, runs a main path (chat stream, ask, the relevance gate, an
 * unexpected error through the global exception filter), captures every Logger call at every
 * level, and looks for the sentinels in all of it, the way the agents' test_log_privacy.py
 * checks their logs. fetch is mocked; the upstream replies are synthetic. The replies are short
 * on purpose: a JSON parse error quotes the start of the text it failed on.
 */

import { Controller, Get, INestApplication, Logger, Module } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { APP_FILTER } from '@nestjs/core';
import { Test } from '@nestjs/testing';
import { lastValueFrom, toArray } from 'rxjs';
import type { StreamEvent } from '@polder-ai/shared-types';
import request from 'supertest';

import { AskService } from '../src/ask/ask.service';
import { ChatStreamService } from '../src/chat/chat-stream.service';
import { SafeExceptionsFilter } from '../src/common/safe-exceptions.filter';
import type { AgentEndpointConfig, FusionConfig, RerankConfig } from '../src/config/configuration';
import { FusionClient } from '../src/fusion/fusion.client';
import { FusionService } from '../src/fusion/fusion.service';
import { ConfluenceClient } from '../src/gateway/confluence.client';
import { FilesystemClient } from '../src/gateway/filesystem.client';
import { GatewayService } from '../src/gateway/gateway.service';
import { JiraClient } from '../src/gateway/jira.client';
import { RerankClient } from '../src/rerank/rerank.client';
import { RerankService } from '../src/rerank/rerank.service';
import { ThreadRelevanceService } from '../src/threads/thread-relevance.service';
import type { ThreadsService } from '../src/threads/threads.service';

/** The sentinels: none of them may appear in any log call. */
const Q = 'qzebra4711';
const DOC = 'dquarter815';
const ANSWER = 'awalrus0042';
const SENTINELS = [Q, DOC, ANSWER];

const QUESTION = `what is the severance package of ${Q}`;
const DOC_TEXT = `Confidential: the reorganization plan names ${DOC}.`;

const FS = 'http://127.0.0.1:7101';
const JIRA = 'http://127.0.0.1:7102';
const RERANK = 'http://127.0.0.1:7103';
const FUSION = 'http://127.0.0.1:7104';

const agentCfg = (endpoint: string): AgentEndpointConfig => ({
  endpoint,
  timeoutMs: 2000,
  topK: 5,
});
const rerankCfg: RerankConfig = {
  enabled: true,
  endpoint: RERANK,
  timeoutMs: 2000,
  topKAfterRerank: 5,
  modelName: 'test-reranker',
};
const fusionCfg: FusionConfig = {
  host: '127.0.0.1',
  port: 7104,
  endpoint: FUSION,
  timeoutMs: 2000,
  streamTimeoutMs: 2000,
  streamIdleTimeoutMs: 2000,
  tokenBudgetPerSource: 1000,
};

const LEVELS = ['log', 'warn', 'error', 'debug', 'verbose', 'fatal'] as const;

/** One logger argument as text: an Error with its name, message, stack and own properties. */
function flatten(value: unknown): string {
  if (value instanceof Error) {
    const own = Object.fromEntries(Object.entries(value));
    return `${value.name} ${value.message} ${value.stack ?? ''} ${JSON.stringify(own)}`;
  }
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function text(body: string, status = 200): Response {
  return new Response(body, { status, headers: { 'content-type': 'text/plain' } });
}

function sseFrames(...chunks: unknown[]): Response {
  const body = chunks.map((c) => `data: ${JSON.stringify(c)}\n\n`).join('');
  return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
}

/** FastAPI's 422 quotes the request it refused: the question and the snippets (#397). */
function echoingValidationError(): Response {
  return json(
    { detail: [{ type: 'value_error', loc: ['body'], msg: 'invalid', input: QUESTION }] },
    422,
  );
}

describe('the gateway logs no question, answer or document text (#397)', () => {
  let calls: unknown[][];
  let fusionReply: () => Response;

  beforeEach(() => {
    calls = [];
    for (const level of LEVELS) {
      jest.spyOn(Logger.prototype, level).mockImplementation((...args: unknown[]) => {
        calls.push(args);
      });
    }
    fusionReply = () => sseFrames({ type: 'token', text: ANSWER }, { type: 'done', citations: [] });
    jest.spyOn(global, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith(FS)) {
        return json({
          hits: [
            {
              title: 'Reorganization',
              domain: 'hr',
              relpath: 'hr/plan.md',
              abspath: '/srv/docs/hr/plan.md',
              extension: 'md',
              chunk: DOC_TEXT,
              score: 0.9,
            },
          ],
        });
      }
      // An agent and the reranker that answer with text instead of JSON: the parse error quotes it.
      if (url.startsWith(JIRA)) return text(`${DOC} ${Q}`);
      if (url.startsWith(RERANK)) return text(`${DOC} ${Q}`);
      if (url.startsWith(FUSION)) return fusionReply();
      throw new Error(`unexpected fetch in a test: ${url}`);
    });
  });

  afterEach(() => jest.restoreAllMocks());

  /** Every captured call as one string, after a check that the path under test logged at all. */
  function logged(): string {
    expect(calls.length).toBeGreaterThan(0);
    return calls.map((args) => args.map(flatten).join(' ')).join('\n');
  }

  function expectNoSentinel(): void {
    const all = logged();
    for (const sentinel of SENTINELS) expect(all).not.toContain(sentinel);
  }

  const gateway = (): GatewayService =>
    new GatewayService(
      new ConfluenceClient(agentCfg('http://127.0.0.1:7100')),
      new JiraClient(agentCfg(JIRA)),
      new FilesystemClient(agentCfg(FS)),
    );
  const fusion = (): FusionService => new FusionService(new FusionClient(fusionCfg));
  const rerank = (): RerankService => new RerankService(new RerankClient(rerankCfg), rerankCfg);
  const passthroughRelevance = {
    filter: async (_q: string, summary?: string) => summary,
  } as unknown as ThreadRelevanceService;

  function chatStream(): Promise<StreamEvent[]> {
    const svc = new ChatStreamService(
      gateway(),
      fusion(),
      rerank(),
      {} as ThreadsService,
      passthroughRelevance,
    );
    return lastValueFrom(
      svc
        .stream({ question: QUESTION }, 'req-397', { sources: ['filesystem', 'jira'] })
        .pipe(toArray()),
    );
  }

  it('chat stream: an answer, a failing agent and a failing reranker', async () => {
    const events = await chatStream();

    // The path ran: the answer streamed, and the failures were logged by type.
    expect(events).toContainEqual({ type: 'token', text: ANSWER });
    const all = logged();
    expect(all).toContain('agent jira failed: SyntaxError');
    expect(all).toContain('rerank failed (SyntaxError)');
    expectNoSentinel();
  });

  it('chat stream: fusion refuses the request with a reply that quotes it', async () => {
    fusionReply = echoingValidationError;
    const events = await chatStream();

    expect(events.at(-1)).toMatchObject({ type: 'error', code: 'fusion_unavailable' });
    expect(logged()).toContain(
      'fusion stream failed: Error: fusion /synthesize/stream returned HTTP 422',
    );
    expectNoSentinel();
  });

  it('chat stream: fusion fails mid-answer with a message of its own', async () => {
    fusionReply = () =>
      sseFrames(
        { type: 'token', text: ANSWER },
        { type: 'error', code: 'inference_failed', message: `${ANSWER} ${Q}` },
      );
    await chatStream();

    expect(logged()).toContain('fusion stream interrupted mid-answer (inference_failed)');
    expectNoSentinel();
  });

  it('relevance gate: a reranker reply that is not JSON', async () => {
    const cfg = new ConfigService({ threads: { followupRelevanceThreshold: 0.5 } });
    const gate = new ThreadRelevanceService(cfg, new RerankClient(rerankCfg));

    expect(await gate.filter(QUESTION, `earlier answer ${ANSWER}`)).toBe(
      `earlier answer ${ANSWER}`,
    );
    expect(logged()).toContain('relevance check failed (SyntaxError)');
    expectNoSentinel();
  });

  describe('an unexpected error reaches the global exception filter', () => {
    let app: INestApplication;
    let thrown: () => Promise<unknown>;

    @Controller()
    class FailingController {
      @Get('fail')
      async fail(): Promise<unknown> {
        return thrown();
      }
    }

    @Module({
      controllers: [FailingController],
      providers: [{ provide: APP_FILTER, useClass: SafeExceptionsFilter }],
    })
    class FailingModule {}

    beforeEach(async () => {
      const moduleRef = await Test.createTestingModule({ imports: [FailingModule] }).compile();
      app = moduleRef.createNestApplication({ logger: false });
      await app.init();
    });

    afterEach(async () => {
      await app.close();
    });

    async function expectSafe500(): Promise<void> {
      const res = await request(app.getHttpServer()).get('/fail');
      expect(res.status).toBe(500);
      expect(res.body).toEqual({ statusCode: 500, message: 'Internal server error' });
      expect(logged()).toContain('unhandled error');
      expectNoSentinel();
    }

    it('ask: fusion refuses the request with a reply that quotes it', async () => {
      fusionReply = echoingValidationError;
      const ask = new AskService(gateway(), fusion(), rerank(), {} as ThreadsService);
      thrown = () => ask.ask({ question: QUESTION, sources: ['filesystem'] }, 'req-397');

      await expectSafe500();
    });

    it('a database error that carries the query parameters', async () => {
      // TypeORM's QueryFailedError keeps the parameters of the failed query on the error.
      thrown = () =>
        Promise.reject(
          Object.assign(new Error('NOT NULL constraint failed: messages.thread_id'), {
            name: 'QueryFailedError',
            query: 'INSERT INTO "messages" ("content") VALUES (?)',
            parameters: [`${QUESTION} ${ANSWER}`],
          }),
        );

      await expectSafe500();
      // Driver errors are logged by name (and code) only: the message can quote a value.
      expect(logged()).toContain('QueryFailedError');
      expect(logged()).not.toContain('NOT NULL constraint failed');
    });

    it('a parse error of an upstream answer', async () => {
      thrown = async () => JSON.parse(`${DOC} ${ANSWER}`) as unknown;

      await expectSafe500();
    });
  });
});
