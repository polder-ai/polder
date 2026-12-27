/**
 * Chat-stream controller — exposes POST /api/chat/stream as Server-Sent Events.
 *
 * NestJS' built-in `@Sse` decorator only registers GET routes; the streaming
 * /api/chat/stream contract requires POST (the client sends an AskRequest
 * body). We therefore manage the SSE response manually:
 *
 *   - set the SSE headers (`text/event-stream`, no-cache, keep-alive)
 *   - subscribe to ChatStreamService.stream() and write `event: <name>\n` +
 *     `data: <json>\n\n` frames per StreamEvent
 *   - on the response `close` event (client disconnect), unsubscribe — which
 *     triggers the teardown that aborts in-flight agent and fusion calls. Not
 *     the request's `close`: that fires as soon as the body has been read
 *
 * Roles and permissions: the user
 * needs `localChat`, and the question fans out only to granted sources —
 * omitted `sources` means every granted source, an explicit one that is not
 * granted is refused. Every check throws before the first SSE header and
 * before the service creates a thread or stores the question, so a refusal
 * is a plain JSON 403 (AccessDeniedBody) the web app can read. The resolved
 * sources are handed to the service explicitly. With access.enabled false
 * the policy grants everything, so the checks are no-ops.
 *
 * A question about a project (`projectId`, ADR 0017) skips the source
 * resolution: it searches only the user's own project, whatever sources the
 * role grants. Instead it needs the `documents` feature and a project of the
 * caller (assertProjectAccess: 404 `projects_disabled`, 403, 404
 * `project_not_found`), again before the first SSE header, so the web app
 * reads a plain JSON error.
 *
 * The files of a chat (#413, ADR 0024) need no check here: the service
 * searches them only for a thread of the caller and only when the user has
 * the `documents` feature, which the controller hands over with the sources.
 *
 * Picked sources (`picks`, #480, ADR 0030) are the only ones searched. A
 * picked agent passes the same grant check as `sources`; the pick
 * `conversation` needs the `documents` feature (403) and a chat with files
 * (409 `source_pick_unavailable`). A refused pick stores nothing and never
 * falls back to the other sources.
 *
 * A calculation (`mode: 'calculate'`, #319, ADR 0023) is a project question:
 * the same checks, plus 400 `calculation_requires_project` without a
 * `projectId` (parseAskRequest), and CalculationStreamService.start: 409
 * `calculation_unavailable` while the agent does not calculate, 429
 * `calculation_busy` (with the agent's `Retry-After`) while another
 * calculation runs. All come before the
 * first SSE header, and a calculation is never answered as an ordinary
 * question instead. The framing and the disconnect handling are the same as
 * for a question, so Stop aborts the agent's calculation.
 */

import { BadRequestException, Body, Controller, Optional, Post, Req, Res } from '@nestjs/common';
import type { Request, Response } from 'express';
import type { Observable, Subscription } from 'rxjs';
import type { AgentSource, StreamEvent } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { requestIdFromHeaders } from '../common/request-context';
import { setRetryAfter } from '../common/retry-after';
import { AskRequestValidationError, invalidRequestBody, parseAskRequest } from '../ask/ask.dto';
import { assertProjectAccess } from '../ask/project-retrieval';
import { assertConversationPick, CONVERSATION_PICK, pickedAgents } from '../commands/source-picks';
import { ProjectsService } from '../projects/projects.service';

import {
  CalculationBusyException,
  CalculationStreamService,
  calculationUnavailable,
} from './calculation-stream.service';
import { ChatStreamService } from './chat-stream.service';

@Controller('api')
export class ChatStreamController {
  constructor(
    private readonly chat: ChatStreamService,
    private readonly policy: AccessPolicyService,
    private readonly projects: ProjectsService,
    /** Calculations (#319); absent in specs that build the controller without them. */
    @Optional() private readonly calculations?: CalculationStreamService,
  ) {}

  @Post('chat/stream')
  async stream(@Body() body: unknown, @Req() req: Request, @Res() res: Response): Promise<void> {
    // Nothing may be written to `res` before these checks: once the SSE
    // headers are out, a 403 or 404 can no longer be sent.
    const access = await this.policy.forRequest(req);
    this.policy.assertFeature(access, 'localChat', req);

    let parsed;
    try {
      parsed = parseAskRequest(body, {
        calculate: true,
        conversationPick: true,
        knownSources: this.policy.agentIds(),
      });
    } catch (err) {
      if (err instanceof AskRequestValidationError) {
        throw new BadRequestException(invalidRequestBody(err));
      }
      throw err;
    }
    let sources: AgentSource[] | undefined;
    if (parsed.projectId !== undefined) {
      await assertProjectAccess(this.projects, this.policy, access, req, parsed.projectId);
    } else if (parsed.picks !== undefined) {
      sources = this.policy.resolveSources(access, pickedAgents(parsed.picks), req);
      if (parsed.picks.includes(CONVERSATION_PICK)) {
        await assertConversationPick(this.projects, this.policy, access, req, parsed.threadId);
      }
    } else {
      sources = this.policy.resolveSources(access, parsed.sources, req);
    }
    const requestId = requestIdFromHeaders(req);
    const userId = (req as Request & { userId?: string }).userId;
    let calculation: Observable<StreamEvent> | undefined;
    if (parsed.mode === 'calculate') {
      // parseAskRequest refused `calculate` without a project.
      if (!this.calculations || parsed.projectId === undefined) throw calculationUnavailable();
      try {
        calculation = await this.calculations.start(
          { ...parsed, projectId: parsed.projectId },
          requestId,
          { userId },
        );
      } catch (err) {
        if (err instanceof CalculationBusyException) setRetryAfter(res, err.retryAfterS);
        throw err;
      }
    }

    res.setHeader('content-type', 'text/event-stream');
    res.setHeader('cache-control', 'no-cache, no-transform');
    res.setHeader('connection', 'keep-alive');
    res.setHeader('x-accel-buffering', 'no'); // disable proxy buffering
    res.flushHeaders?.();

    let sub: Subscription | undefined;
    const onClose = (): void => {
      // Triggered on client disconnect — unsubscribe propagates AbortController.abort().
      sub?.unsubscribe();
    };
    res.on('close', onClose);

    const events: Observable<StreamEvent> =
      calculation ??
      this.chat.stream(parsed, requestId, {
        userId,
        sources,
        documents: access.features.documents === true,
      });
    sub = events.subscribe({
      next: (evt: StreamEvent) => {
        res.write(`event: ${namedEventFor(evt)}\n`);
        res.write(`data: ${JSON.stringify(evt)}\n\n`);
      },
      error: (err: unknown) => {
        const message = err instanceof Error ? err.message : String(err);
        const fatal: StreamEvent = {
          type: 'error',
          source: 'fatal',
          code: 'stream_failed',
          message,
        };
        res.write(`event: error\n`);
        res.write(`data: ${JSON.stringify(fatal)}\n\n`);
        res.off('close', onClose);
        res.end();
      },
      complete: () => {
        res.off('close', onClose);
        res.end();
      },
    });
    // A client that left during the checks above fired `close` before the listener. Subscribed
    // first all the same: only the teardown aborts a calculation that already started.
    if (res.destroyed) sub.unsubscribe();
  }
}

function namedEventFor(evt: StreamEvent): string {
  switch (evt.type) {
    case 'phase':
      return evt.phase;
    case 'token':
      return 'token';
    case 'done':
      return 'done';
    case 'error':
      return 'error';
  }
}
