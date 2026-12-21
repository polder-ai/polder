/**
 * A fourth agent end to end (ADR 0025 step 4b): an installation with a synthetic `wiki` manifest
 * next to the built-in jira one, and an `agents.wiki` block in polder.yaml. Nothing in the
 * gateway, the shared types or this test names `wiki` as a built-in agent.
 *
 * The real loadConfig() reads the temporary installation, the real V1AgentClient queries the
 * agent (fetch is mocked: `/healthz` and `/v1/search` answer for `wiki` only), the real
 * AccessPolicyService grants it through a custom role, and the real ChatStreamController and
 * ChatStreamService stream its phases. Fusion answers with one token. Every value is synthetic.
 */

import { mkdirSync, mkdtempSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { INestApplication, Logger } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { AgentSearchHit, Snippet } from '@polder-ai/shared-types';
import type { NextFunction, Request, Response } from 'express';
import { of } from 'rxjs';
import request from 'supertest';
import { DataSource } from 'typeorm';

import { AccessPolicyService } from '../access/access-policy.service';
import { accessSettingsFrom } from '../access/access.settings';
import { ACTOR, REQUIRED_GROUP, customRole, testSettings } from '../access/access.test-utils';
import { accessHarness } from '../access/access.test-utils';
import { shippedManifestText } from '../config/agent-manifests.test-utils';
import { loadConfig, type PolderConfig } from '../config/configuration';
import type { FusionService } from '../fusion/fusion.service';
import { GatewayService } from '../gateway/gateway.service';
import { createAgentClients } from '../gateway/v1-agent.client';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { UserEntity } from '../persistence/entities/user.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';
import { ProjectsService } from '../projects/projects.service';
import type { RerankService } from '../rerank/rerank.service';
import type { ThreadRelevanceService } from '../threads/thread-relevance.service';
import { ThreadsService } from '../threads/threads.service';

import { ChatStreamController } from './chat-stream.controller';
import { ChatStreamService } from './chat-stream.service';

const USER_ID = 'user-wiki';
const WIKI_TEAM = 'Team_Wiki';
const WIKI_ENDPOINT = 'http://127.0.0.1:7300';

const WIKI_MANIFEST = [
  'id: wiki',
  'display_name: Team wiki',
  'version: 0.1.0',
  'contract: "1.0"',
  'capabilities: [search]',
  'port: 7300',
  // Ignored for an agent that is not built in: agents.wiki.enabled: true enables it.
  'default_enabled: false',
  '',
].join('\n');

const WIKI_HIT: AgentSearchHit = {
  n: 1,
  score: 0.8,
  text: 'The onboarding page lists the first-week tasks.',
  chunk_index: 0,
  shard: 'handbook',
  document: {
    id: 'page:42',
    title: 'Onboarding',
    source_url: 'https://wiki.example.test/pages/42',
    path: null,
    author: null,
    created_at: null,
    modified_at: null,
    access: null,
  },
  images: [],
  extra: {},
};

function json(body: unknown): globalThis.Response {
  return new globalThis.Response(JSON.stringify(body), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  });
}

const passthroughRerank = {
  rerank: async (_q: string, snippets: Snippet[]) => ({
    snippets,
    applied: false,
    latencyMs: null,
    fallbackReason: 'disabled',
  }),
} as unknown as RerankService;

const passthroughRelevance = {
  filter: async (_q: string, summary?: string) => summary,
} as unknown as ThreadRelevanceService;

function threadsService(ds: DataSource): ThreadsService {
  const cfg = {
    get: (k: string) =>
      k === 'threads'
        ? { databasePath: ':memory:', lastN: 10, followupContextTurns: 1, autoTitleMaxChars: 60 }
        : undefined,
  } as unknown as ConfigService;
  return new ThreadsService(cfg, ds.getRepository(ThreadEntity), ds.getRepository(MessageEntity));
}

/** Stands in for the AuthGuard (session groups from a test header) and IdentityMiddleware. */
function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  const header = req.header('x-test-groups') ?? '';
  (req as Request & { session?: unknown }).session = {
    sub: 'sub-wiki',
    authorized: true,
    groups: header ? header.split(',') : [],
    iat: 0,
    exp: 0,
  };
  (req as Request & { userId?: string }).userId = USER_ID;
  next();
}

/** The `phase` values of an SSE body, in order. */
function phases(text: string): string[] {
  return [...text.matchAll(/"phase":"([^"]+)"/g)].map((m) => m[1] ?? '');
}

describe('a fourth agent with a manifest and an agents.<id> block (ADR 0025 step 4b)', () => {
  let dir: string;
  let cfg: PolderConfig;
  let ds: DataSource;
  let app: INestApplication;
  let fetchMock: jest.SpyInstance;

  beforeAll(() => {
    jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterAll(() => {
    jest.restoreAllMocks();
  });

  beforeEach(async () => {
    dir = realpathSync.native(mkdtempSync(join(tmpdir(), 'polder-wiki-')));
    for (const [id, text] of [
      ['jira', shippedManifestText('jira')],
      ['wiki', WIKI_MANIFEST],
    ]) {
      mkdirSync(join(dir, 'agents', id), { recursive: true });
      writeFileSync(join(dir, 'agents', id, 'agent.yaml'), text);
    }
    writeFileSync(
      join(dir, 'polder.yaml'),
      'identity: {allowAnonymousIdentity: true}\nagents:\n  wiki: {enabled: true, topK: 4}\n',
    );
    const warn = jest.fn();
    cfg = loadConfig({ env: {}, cwd: dir, warn });
    expect(warn).not.toHaveBeenCalled();

    // Only the wiki agent answers; any other call fails the test.
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === `${WIKI_ENDPOINT}/healthz`) {
        return json({ status: 'ok', agent: 'wiki', version: '0.1.0', contract: '1.0' });
      }
      if (url === `${WIKI_ENDPOINT}/v1/search`) return json({ hits: [WIKI_HIT] });
      throw new Error(`unexpected fetch ${url}`);
    });

    ds = await createInMemoryDataSource();
    await ds.getRepository(UserEntity).insert({ id: USER_ID, createdAt: 1, lastSeenAt: 1 });
    // The registry from the loaded config; the SSO groups of the access test settings.
    const { agents, agentInfo } = accessSettingsFrom(cfg);
    const h = await accessHarness(testSettings({ agents, agentInfo }), { ds });
    await h.policy.createRole(
      customRole({
        groupName: WIKI_TEAM,
        label: 'Wiki readers',
        sources: ['wiki'],
        features: { localChat: true, documents: false },
      }),
      ACTOR,
    );

    const fusion = {
      synthesizeStream: jest.fn(() =>
        of(
          { type: 'token', text: 'See the onboarding page [wiki-1-0].' },
          { type: 'done', citations: [{ snippetId: 'wiki-1-0', positions: [26] }] },
        ),
      ),
    } as unknown as FusionService;
    const chat = new ChatStreamService(
      new GatewayService(createAgentClients(cfg.agents)),
      fusion,
      passthroughRerank,
      threadsService(ds),
      passthroughRelevance,
    );
    const moduleRef = await Test.createTestingModule({
      controllers: [ChatStreamController],
      providers: [
        { provide: ChatStreamService, useValue: chat },
        { provide: AccessPolicyService, useValue: h.policy },
        { provide: ProjectsService, useValue: {} },
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    app.use(fakeSession);
    await app.init();
  });

  afterEach(async () => {
    await app?.close();
    if (ds?.isInitialized) await ds.destroy();
    fetchMock.mockRestore();
    rmSync(dir, { recursive: true, force: true });
  });

  function post(groups: string[], body: Record<string, unknown>): request.Test {
    return request(app.getHttpServer())
      .post('/api/chat/stream')
      .set('x-test-groups', groups.join(','))
      .send(body);
  }

  it('enables the agent from its manifest and block, after the built-in ones', () => {
    expect(Object.keys(cfg.agents)).toEqual(['jira', 'wiki']);
    expect(cfg.agents['wiki']).toMatchObject({
      displayName: 'Team wiki',
      endpoint: WIKI_ENDPOINT,
      topK: 4,
    });
  });

  it('queries the agent for a role that grants it and streams its phases', async () => {
    const res = await post([WIKI_TEAM], { question: 'What do I do in my first week?' });

    expect(res.status).toBe(201);
    expect(res.headers['content-type']).toMatch(/^text\/event-stream/);
    expect(phases(res.text)).toEqual(
      expect.arrayContaining(['gateway.start', 'agent.wiki.fetching', 'agent.wiki.done']),
    );
    expect(phases(res.text).some((p) => p.startsWith('agent.jira.'))).toBe(false);
    expect(res.text).toContain('"id":"wiki-1-0"');
    expect(res.text).toContain('event: done');
    const searched = fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/v1/search'));
    expect(searched).toHaveLength(1);
    expect(JSON.parse(String((searched[0]?.[1] as RequestInit).body))).toMatchObject({ top_k: 4 });
  });

  it('accepts the agent by name in `sources`, and refuses it to a role without it', async () => {
    expect((await post([WIKI_TEAM], { question: 'q', sources: ['wiki'] })).status).toBe(201);

    const res = await post([WIKI_TEAM], { question: 'q', sources: ['jira'] });
    expect(res.status).toBe(403);
    expect(res.body).toEqual({
      statusCode: 403,
      code: 'source_not_granted',
      message: 'Your role does not grant access to the source Jira.',
      source: 'jira',
    });
  });

  it('names the agent by its manifest display name in a denial', async () => {
    // The Standard role was seeded with every enabled agent; take wiki away from it.
    const policy = app.get(AccessPolicyService);
    const standard = (await policy.listRoles()).find((r) => r.kind === 'default');
    expect(standard?.sources).toEqual(['jira', 'wiki']);
    await policy.updateRole(
      standard!.id,
      { ...standard!, sources: ['jira'], version: standard!.version },
      ACTOR,
    );

    const res = await post([REQUIRED_GROUP], { question: 'q', sources: ['wiki'] });
    expect(res.status).toBe(403);
    expect(res.body).toMatchObject({
      code: 'source_not_granted',
      message: 'Your role does not grant access to the source Team wiki.',
      source: 'wiki',
    });
  });

  it('refuses a source that is not an enabled agent as a bad request', async () => {
    const res = await post([WIKI_TEAM], { question: 'q', sources: ['confluence'] });
    expect(res.status).toBe(400);
    expect(res.body).toMatchObject({ code: 'invalid_request', field: 'sources' });
  });
});
