/**
 * A question about one of the user's projects (AskRequest.projectId, ADR 0017), shared by
 * POST /api/ask and POST /api/chat/stream:
 *
 *   - assertProjectAccess: the controller's checks, before any SSE header and before a thread
 *     or message is stored. In order: 404 `projects_disabled`, 403 `feature_not_granted` for
 *     `documents` (the feature of the Projects routes), 404 `project_not_found` (unknown id,
 *     or a project of another user). The role's `sources` do not apply: the project is the
 *     user's own.
 *   - projectSearch: the retrieval the services run in place of the agent fan-out
 *     (the `project` option of GatewayService.fanOut / fanOutObservable). A failure rejects
 *     with an Error whose message is only the ApiErrorCode it maps to
 *     (`project_agent_unavailable`, `project_agent_error`, `project_not_found`, …): it becomes
 *     the `agent.project.skipped` reason and `agentErrors.project`, so it must never carry a
 *     host, a path or text.
 *   - conversationSearch (#413, ADR 0024): the same for the hidden project of the chat the
 *     question belongs to, as the extra `conversation` retrieval (POST /api/chat/stream only).
 *     Its hits are never cut by rerank (rerankTopK, afterRerank).
 *   - projectCoverageNote and sourcesCoverageNote: the note under an answer that used fewer
 *     documents than the project holds (#318), or, under All sources, fewer than were found
 *     (#418). projectDocumentTotal and projectCoverageText are its two halves, for the stream,
 *     which counts before fusion starts and writes the note when it ends.
 *   - snippetsRead: the snippets fusion put in front of the model, without the ones it left out
 *     for its context budget (#381); the notes, the source list and the thread use those.
 */

import type { Request } from 'express';
import type { EffectiveAccess, Snippet } from '@polder-ai/shared-types';

import type { AccessPolicyService } from '../access/access-policy.service';
import { coverageText, sourcesCoverageText, type Language } from '../common/answer-texts';
import { mapAgentError, projectNotFound } from '../projects/projects.errors';
import type { ProjectsService } from '../projects/projects.service';
import { keptCopyId } from '../rerank/repeats';

/** The skipped reason when a failure maps to no ApiErrorCode. */
const FALLBACK_REASON = 'project_agent_error';

/** Throws the HTTP error that refuses a question about `projectId`; resolves when it may run. */
export async function assertProjectAccess(
  projects: ProjectsService,
  policy: AccessPolicyService,
  access: EffectiveAccess,
  req: Request,
  projectId: string,
): Promise<void> {
  projects.assertEnabled();
  policy.assertFeature(access, 'documents', req);
  const userId = (req as Request & { userId?: string }).userId;
  if (!userId) throw projectNotFound();
  await projects.requireProject(userId, projectId);
}

export interface ProjectSearchOptions {
  topK?: number;
  requestId?: string;
  signal?: AbortSignal;
}

/**
 * The search of `projectId` for `question`, for GatewayService's `project` option. Without a
 * ProjectsService or a userId (legacy and test paths) it fails as `project_not_found`.
 */
export function projectSearch(
  projects: ProjectsService | undefined,
  userId: string | undefined,
  projectId: string,
  question: string,
  options: ProjectSearchOptions = {},
): () => Promise<Snippet[]> {
  return searchOf(projects, userId, projectId, question, options, 'project');
}

/**
 * The search of the chat's project `projectId` (ProjectsService.conversationProjectId) for
 * `question`, for GatewayService's `conversation` option: snippets of source `conversation`.
 * Fails as projectSearch does.
 */
export function conversationSearch(
  projects: ProjectsService | undefined,
  userId: string | undefined,
  projectId: string,
  question: string,
  options: ProjectSearchOptions = {},
): () => Promise<Snippet[]> {
  return searchOf(projects, userId, projectId, question, options, 'conversation');
}

function searchOf(
  projects: ProjectsService | undefined,
  userId: string | undefined,
  projectId: string,
  question: string,
  options: ProjectSearchOptions,
  source: 'project' | 'conversation',
): () => Promise<Snippet[]> {
  return async () => {
    if (!projects || !userId) throw new Error('project_not_found');
    try {
      return await projects.searchProject(
        userId,
        projectId,
        question,
        options.topK,
        { requestId: options.requestId, signal: options.signal },
        source,
      );
    } catch (err) {
      throw new Error(failureReason(err));
    }
  };
}

/** The ApiErrorCode of a failed project search (see mapAgentError), else FALLBACK_REASON. */
function failureReason(err: unknown): string {
  const body = mapAgentError(err).getResponse();
  if (typeof body === 'object' && body !== null) {
    const code = (body as { code?: unknown }).code;
    if (typeof code === 'string') return code;
  }
  return FALLBACK_REASON;
}

/**
 * The rerank cut for a question: none for a project question (rerank orders the project's hits
 * but keeps all of them, so every document the search returned reaches fusion) and none when
 * the chat's own files (`conversation`) are among the snippets (afterRerank then cuts the
 * others), else the configured `rerank.topKAfterRerank` (undefined).
 */
export function rerankTopK(projectId: string | undefined, snippets: Snippet[]): number | undefined {
  return projectId === undefined && !snippets.some(isConversation)
    ? undefined
    : Math.max(snippets.length, 1);
}

/**
 * The snippets that reach fusion after rerank. When the chat's own files were among them,
 * rerank ordered all and cut none (rerankTopK): every `conversation` snippet stays, and of the
 * others the first `topKAfterRerank` in rerank order, which is what rerank's own cut would have
 * kept. A project question keeps everything, as before. `ranked` comes back unchanged when
 * rerank was not applied (it cut nothing then either), without a conversation snippet, or
 * without a limit.
 */
export function afterRerank(
  ranked: Snippet[],
  options: { projectId?: string; applied: boolean; topKAfterRerank?: number },
): Snippet[] {
  const limit = options.topKAfterRerank;
  if (
    options.projectId !== undefined ||
    !options.applied ||
    limit === undefined ||
    !ranked.some(isConversation)
  ) {
    return ranked;
  }
  let others = 0;
  return ranked.filter((s) => isConversation(s) || ++others <= limit);
}

function isConversation(s: Snippet): boolean {
  return s.source === 'conversation';
}

/**
 * The snippets the model read: `sent` (what the gateway gave fusion) without the ids fusion
 * reports in `droppedSnippetIds` (#381). All of `sent` when fusion left none out, or predates
 * the field.
 */
export function snippetsRead(
  sent: Snippet[],
  droppedSnippetIds: readonly string[] | null | undefined,
): Snippet[] {
  if (!droppedSnippetIds || droppedSnippetIds.length === 0) return sent;
  const dropped = new Set(droppedSnippetIds);
  return sent.filter((s) => !dropped.has(s.id));
}

/**
 * The sentence added to a project answer that used fewer documents than the project has, for
 * example "This answer uses 8 of the 13 documents in this project.", in `language`; undefined
 * when it used all of them, for a question that is not about a project, or when the count is
 * not available. `snippets` are the ones the model read (snippetsRead). Never throws: a failed
 * count only leaves the sentence out.
 */
export async function projectCoverageNote(
  projects: ProjectsService | undefined,
  projectId: string | undefined,
  snippets: Snippet[],
  language: Language,
): Promise<string | undefined> {
  if (snippets.length === 0) return undefined;
  const total = await projectDocumentTotal(projects, projectId);
  return projectCoverageText(projectId, snippets, total, language);
}

/**
 * The number of documents in `projectId`, for projectCoverageText; undefined for a question
 * that is not about a project, without a ProjectsService, or when the count fails. Never throws.
 */
export async function projectDocumentTotal(
  projects: ProjectsService | undefined,
  projectId: string | undefined,
): Promise<number | undefined> {
  if (!projects || projectId === undefined) return undefined;
  try {
    return await projects.documentCount(projectId);
  } catch {
    return undefined;
  }
}

/**
 * projectCoverageNote's sentence from a `total` counted beforehand (projectDocumentTotal):
 * undefined without a project, a total, or a snippet, and when `snippets` cover `total`
 * documents.
 */
export function projectCoverageText(
  projectId: string | undefined,
  snippets: Snippet[],
  total: number | undefined,
  language: Language,
): string | undefined {
  if (projectId === undefined || total === undefined || snippets.length === 0) return undefined;
  const used = new Set<string>();
  for (const s of snippets) {
    const documentId = s.metadata?.['documentId'];
    if (s.source === 'project' && typeof documentId === 'string') used.add(documentId);
  }
  if (used.size >= total) return undefined;
  return coverageText(language, used.size, total);
}

/**
 * The sentence added to an answer from All sources when rerank left out documents the agents
 * found (#418), for example "This answer uses the 5 best-matching documents; more documents were
 * found.", in `language`. `found` are the snippets before rerank, `used` the ones the model
 * read (snippetsRead: what fusion got, without the ones it left out for its budget, #381).
 * Documents are counted as the web app's source list groups them (one entry per document, see
 * documentKey). The chat's own files (`conversation`) are never cut and do not count. A snippet
 * rerank dropped as a repeat (#531) is covered when the model read the copy that stayed, so its
 * document is not left out on that account. Undefined for a project question
 * (projectCoverageNote covers it) and when no document was left out.
 */
export function sourcesCoverageNote(
  projectId: string | undefined,
  found: Snippet[],
  used: Snippet[],
  language: Language,
): string | undefined {
  if (projectId !== undefined) return undefined;
  const usedDocuments = new Set(used.filter((s) => !isConversation(s)).map(documentKey));
  if (usedDocuments.size === 0) return undefined;
  const readIds = new Set(used.map((s) => s.id));
  const covered = (s: Snippet): boolean => {
    const copy = keptCopyId(s);
    return usedDocuments.has(documentKey(s)) || (copy !== undefined && readIds.has(copy));
  };
  const leftOut = found.some((s) => !isConversation(s) && !covered(s));
  return leftOut ? sourcesCoverageText(language, usedDocuments.size) : undefined;
}

/**
 * The document a snippet comes from, as the web app's source list groups snippets
 * (sources-list.component.ts, groupKey): a project document by its `documentId`, any other by
 * the `documentKey` of the guards when it has one, else its link, its path, or its title.
 */
function documentKey(s: Snippet): string {
  const documentId = s.metadata?.['documentId'];
  if (s.source === 'project' || s.source === 'conversation') {
    return `${s.source}|${typeof documentId === 'string' ? documentId : s.title}`;
  }
  if (s.documentKey) return `${s.source}|${s.documentKey}`;
  const path = s.metadata?.['path'];
  return `${s.source}|${s.url || (typeof path === 'string' ? path : '') || s.title}`;
}
