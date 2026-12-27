/**
 * The sources a user picked for one question (AskRequest.picks, #480, ADR 0030), shared by the
 * question routes. parseAskRequest checks the shape and the names; this module turns the checked
 * picks into what is searched:
 *
 *   - pickedAgents: exactly the picked agents. Only `conversation` picked is an empty list, which
 *     queries no agent; it never means "every agent".
 *   - searchesConversation: the files of the chat are searched only when picked, and with a
 *     question without picks, as before.
 *   - assertConversationPick: the controller's check of a picked `conversation`, before any SSE
 *     header and before a thread or message is stored.
 *
 * Whether the user may search a picked agent is AccessPolicyService.resolveSources (403
 * `source_not_granted`). A refused pick is an error, never a search of the other sources.
 */

import type { HttpException } from '@nestjs/common';
import type { AgentSource, EffectiveAccess, SourcePick } from '@polder-ai/shared-types';
import type { Request } from 'express';

import type { AccessPolicyService } from '../access/access-policy.service';
import { projectError } from '../projects/projects.errors';
import type { ProjectsService } from '../projects/projects.service';

/** The pick that is no agent: the files of the chat, or of the incognito session. */
export const CONVERSATION_PICK = 'conversation' satisfies SourcePick;

/** The agents among `picks`; empty when only the chat's files are picked. */
export function pickedAgents(picks: readonly SourcePick[]): AgentSource[] {
  return picks.filter((pick) => pick !== CONVERSATION_PICK);
}

/** True when a question with these picks searches the files of its chat. */
export function searchesConversation(picks: readonly SourcePick[] | undefined): boolean {
  return picks === undefined || picks.includes(CONVERSATION_PICK);
}

/** 409 `source_pick_unavailable`: the picked files are not there. */
export const conversationPickUnavailable = (): HttpException =>
  projectError(
    409,
    'source_pick_unavailable',
    'This chat has no files to search. Add a file, or remove the pick.',
    'picks',
  );

/**
 * Refuses a picked `conversation` that has nothing to search: 403 `feature_not_granted` without
 * the `documents` feature (the files are searched only with it), 409 `source_pick_unavailable`
 * for a new chat, a chat without files, a chat of another user, and while projects are off.
 */
export async function assertConversationPick(
  projects: ProjectsService,
  policy: AccessPolicyService,
  access: EffectiveAccess,
  req: Request,
  threadId: string | undefined,
): Promise<void> {
  policy.assertFeature(access, 'documents', req);
  const userId = (req as Request & { userId?: string }).userId;
  if (!userId || threadId === undefined) throw conversationPickUnavailable();
  if ((await projects.conversationProjectId(userId, threadId)) === null) {
    throw conversationPickUnavailable();
  }
}
