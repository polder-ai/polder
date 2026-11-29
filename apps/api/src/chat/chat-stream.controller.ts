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
 *   - on the request `close` event (client disconnect), unsubscribe — which
 *     triggers the teardown that aborts in-flight agent and fusion calls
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
 */

import { BadRequestException, Body, Controller, Post, Req, Res } from '@nestjs/common';
import type { Request, Response } from 'express';
import type { Subscription } from 'rxjs';
import type { AgentSource, StreamEvent } from '@polder-ai/shared-types';

import { AccessPolicyService } from '../access/access-policy.service';
import { requestIdFromHeaders } from '../common/request-context';
import { AskRequestValidationError, invalidRequestBody, parseAskRequest } from '../ask/ask.dto';
import { assertProjectAccess } from '../ask/project-retrieval';
import { ProjectsService } from '../projects/projects.service';

import { ChatStreamService } from './chat-stream.service';

@Controller('api')
export class ChatStreamController {
  constructor(
    private readonly chat: ChatStreamService,
    private readonly policy: AccessPolicyService,
    private readonly projects: ProjectsService,
  ) {}

  @Post('chat/stream')
  async stream(@Body() body: unknown, @Req() req: Request, @Res() res: Response): Promise<void> {
    // Nothing may be written to `res` before these checks: once the SSE
    // headers are out, a 403 or 404 can no longer be sent.
    const access = await this.policy.forRequest(req);
    this.policy.assertFeature(access, 'localChat', req);

    let parsed;
    try {
      parsed = parseAskRequest(body);
    } catch (err) {
      if (err instanceof AskRequestValidationError) {
        throw new BadRequestException(invalidRequestBody(err));
      }
      throw err;
    }
    let sources: AgentSource[] | undefined;
    if (parsed.projectId !== undefined) {
      await assertProjectAccess(this.projects, this.policy, access, req, parsed.projectId);
    } else {
      sources = this.policy.resolveSources(access, parsed.sources, req);
    }
    const requestId = requestIdFromHeaders(req);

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
    req.on('close', onClose);

    const userId = (req as Request & { userId?: string }).userId;
    sub = this.chat.stream(parsed, requestId, { userId, sources }).subscribe({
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
        req.off('close', onClose);
        res.end();
      },
      complete: () => {
        req.off('close', onClose);
        res.end();
      },
    });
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
