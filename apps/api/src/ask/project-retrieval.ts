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
 */

import type { Request } from 'express';
import type { EffectiveAccess, Snippet } from '@polder-ai/shared-types';

import type { AccessPolicyService } from '../access/access-policy.service';
import { coverageText, type Language } from '../common/answer-texts';
import { mapAgentError, projectNotFound } from '../projects/projects.errors';
import type { ProjectsService } from '../projects/projects.service';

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
  return async () => {
    if (!projects || !userId) throw new Error('project_not_found');
    try {
      return await projects.searchProject(userId, projectId, question, options.topK, {
        requestId: options.requestId,
        signal: options.signal,
      });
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
 * but keeps all of them, so every document the search returned reaches fusion), else the
 * configured `rerank.topKAfterRerank` (undefined).
 */
export function rerankTopK(projectId: string | undefined, snippets: Snippet[]): number | undefined {
  return projectId === undefined ? undefined : Math.max(snippets.length, 1);
}

/**
 * The sentence added to a project answer that used fewer documents than the project has, for
 * example "This answer uses 8 of the 13 documents in this project.", in `language`; undefined
 * when it used all of them, for a question that is not about a project, or when the count is
 * not available. Never throws: a failed count only leaves the sentence out.
 */
export async function projectCoverageNote(
  projects: ProjectsService | undefined,
  projectId: string | undefined,
  snippets: Snippet[],
  language: Language,
): Promise<string | undefined> {
  if (!projects || projectId === undefined || snippets.length === 0) return undefined;
  const used = new Set<string>();
  for (const s of snippets) {
    const documentId = s.metadata?.['documentId'];
    if (s.source === 'project' && typeof documentId === 'string') used.add(documentId);
  }
  let total: number;
  try {
    total = await projects.documentCount(projectId);
  } catch {
    return undefined;
  }
  if (used.size >= total) return undefined;
  return coverageText(language, used.size, total);
}
