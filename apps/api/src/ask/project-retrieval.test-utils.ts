/**
 * Test helpers for project questions on /api/ask and /api/chat/stream: the real
 * ProjectsService on an in-memory database with a fake agent client, a project with one
 * uploaded (synthetic) document, and a GatewayService whose agent clients fail the test when
 * called. Imported only from *.spec.ts files.
 */

import { ConfigService } from '@nestjs/config';
import type { AgentSource, Snippet } from '@polder-ai/shared-types';
import { DataSource } from 'typeorm';

import type { ProjectsConfig } from '../config/configuration';
import { GatewayService } from '../gateway/gateway.service';
import type { AgentSearchClient } from '../gateway/v1-agent.client';
import { MessageEntity } from '../persistence/entities/message.entity';
import { ProjectDocumentEntity } from '../persistence/entities/project-document.entity';
import { ProjectEntity } from '../persistence/entities/project.entity';
import type { ProjectsAgentClient } from '../projects/projects.client';
import { ProjectsService } from '../projects/projects.service';
import { syntheticFile } from '../projects/projects.test-utils';
import type { RerankService } from '../rerank/rerank.service';
import { ThreadEntity } from '../persistence/entities/thread.entity';
import { ThreadsService } from '../threads/threads.service';

export interface FakeProjectsAgent {
  configured: boolean;
  status: jest.Mock;
  listProjects: jest.Mock;
  putDocument: jest.Mock;
  listDocuments: jest.Mock;
  deleteDocument: jest.Mock;
  deleteProject: jest.Mock;
  search: jest.Mock;
  /** `GET /projects/status`: projects served, calculations off (#319). */
  features: jest.Mock;
}

export function fakeProjectsAgent(): FakeProjectsAgent {
  return {
    configured: true,
    status: jest.fn().mockResolvedValue(true),
    listProjects: jest.fn().mockResolvedValue([]),
    putDocument: jest.fn(async (_pid: string, did: string, _ext: string, bytes: Buffer) => ({
      id: did,
      status: 'queued' as const,
      sha256: '0'.repeat(64),
      sizeBytes: bytes.length,
    })),
    listDocuments: jest.fn().mockResolvedValue([]),
    deleteDocument: jest.fn().mockResolvedValue(true),
    deleteProject: jest.fn().mockResolvedValue(0),
    search: jest.fn().mockResolvedValue([]),
    features: jest.fn().mockResolvedValue({ available: true, calculate: false }),
  };
}

export function projectsConfig(over: Partial<ProjectsConfig> = {}): ProjectsConfig {
  return {
    enabled: true,
    maxFileSizeMb: 1,
    allowedExtensions: ['pdf', 'docx', 'xlsx', 'txt', 'md', 'html'],
    maxDocumentsPerProject: 5,
    maxProjectsPerUser: 5,
    maxBytesPerUser: 100_000,
    timeoutMs: 1000,
    topK: 8,
    maxSources: 16,
    scoreFloor: null,
    ...over,
  };
}

export function threadsOn(ds: DataSource): ThreadsService {
  const cfg = {
    get: (k: string) =>
      k === 'threads'
        ? { databasePath: ':memory:', lastN: 10, followupContextTurns: 1, autoTitleMaxChars: 60 }
        : undefined,
  } as unknown as ConfigService;
  return new ThreadsService(cfg, ds.getRepository(ThreadEntity), ds.getRepository(MessageEntity));
}

export function projectsOn(
  ds: DataSource,
  agent: FakeProjectsAgent,
  threads: ThreadsService,
  over: Partial<ProjectsConfig> = {},
): ProjectsService {
  const cfg = projectsConfig(over);
  return new ProjectsService(
    cfg,
    ds.getRepository(ProjectEntity),
    ds.getRepository(ProjectDocumentEntity),
    agent as unknown as ProjectsAgentClient,
    threads,
    cfg.maxFileSizeMb,
  );
}

/** A project of `userId` holding one synthetic text document; returns both ids. */
export async function seedProject(
  projects: ProjectsService,
  userId: string,
): Promise<{ projectId: string; documentId: string }> {
  const project = await projects.create(userId, 'Synthetic project');
  const uploaded = await projects.upload(userId, project.id, {
    originalName: 'Synthetic notes.txt',
    buffer: syntheticFile('txt'),
  });
  return { projectId: project.id, documentId: uploaded.document.id };
}

/** The agent clients of a GatewayService: each fails the test when it is queried. */
export interface AgentSpies {
  confluence: jest.Mock;
  jira: jest.Mock;
  filesystem: jest.Mock;
}

/** The AGENT_CLIENTS of a GatewayService, from one search mock per agent, in the given order. */
export function agentClients(
  searches: Partial<Record<AgentSource, jest.Mock>>,
): ReadonlyMap<AgentSource, AgentSearchClient> {
  return new Map(
    Object.entries(searches).map(([id, search]) => [
      id as AgentSource,
      { id: id as AgentSource, search } as AgentSearchClient,
    ]),
  );
}

export function gatewayWithoutAgents(): { gateway: GatewayService; agents: AgentSpies } {
  const refuse = (): jest.Mock =>
    jest.fn().mockRejectedValue(new Error('an agent was queried for a project question'));
  const agents: AgentSpies = { confluence: refuse(), jira: refuse(), filesystem: refuse() };
  const gateway = new GatewayService(agentClients({ ...agents }));
  return { gateway, agents };
}

/** A reranker that keeps the order (rerank disabled). */
export const passthroughRerank = {
  rerank: async (_q: string, snippets: Snippet[]) => ({
    snippets,
    applied: false,
    latencyMs: null,
    fallbackReason: 'disabled',
  }),
} as unknown as RerankService;
