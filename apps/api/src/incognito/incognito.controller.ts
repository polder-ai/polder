/**
 * IncognitoController — /api/incognito (ADR 0020, #252): incognito sessions, their files, and
 * their questions, behind the global AuthGuard and UserThrottlerGuard:
 *
 *   POST   /api/incognito/sessions                      → 201 IncognitoSessionResponse
 *   GET    /api/incognito/sessions/:sid                 → IncognitoSessionResponse
 *   POST   /api/incognito/sessions/:sid/heartbeat       → IncognitoSessionResponse
 *   POST   /api/incognito/sessions/:sid/uploads         (multipart) → 202 CreateUploadResponse
 *   DELETE /api/incognito/sessions/:sid/uploads/:id     → IncognitoSessionResponse
 *   POST   /api/incognito/sessions/:sid/chat/stream     IncognitoAskRequest → SSE
 *   POST   /api/incognito/sessions/:sid/end             (body ignored; the pagehide beacon) → 204
 *   DELETE /api/incognito/sessions/:sid                 → 204
 *
 * - Every response, errors and the event stream included, carries `Cache-Control: no-store`
 *   (NoStoreMiddleware, which runs before any guard).
 * - Guards, in order: IncognitoEnabledGuard (404 `incognito_disabled`),
 *   IncognitoTrustedRequestGuard (403 `untrusted_request`: no cross-site request reaches a
 *   session). Its Host rule is that of TrustedHostMiddleware, which guards the chat routes:
 *   with OIDC sign-in on a network address any Host passes, as for chat. Its Origin rule is
 *   TrustedRequestGuard's, on every method (GET too). Starting a session,
 *   adding a file and asking need the `localChat` and `documents` features; leaving never does,
 *   so a user whose access changed can still end a session.
 * - The upload route checks the session's owner in IncognitoSessionGuard, before the
 *   FileInterceptor buffers anything, and reserves the body in the gateway's memory budget of
 *   uploads in flight (UploadMemoryInterceptor, #386: 503 `upload_busy` when it does not fit).
 * - The question route accepts `question`, `topK` and `picks` only (400 `invalid_request` for any
 *   other field), searches the agents the caller may read plus the session's files, and stores
 *   nothing. The only pick is `conversation` (#480, ADR 0030): then only the session's files are
 *   searched, or 409 `source_pick_unavailable` in a session without files. This controller injects
 *   neither ThreadsService nor ProjectsService.
 */

import {
  BadRequestException,
  Body,
  type CanActivate,
  Controller,
  Delete,
  ExecutionContext,
  Get,
  HttpCode,
  Injectable,
  Logger,
  type NestMiddleware,
  Param,
  Post,
  Req,
  Res,
  UploadedFile,
  UseFilters,
  UseGuards,
  UseInterceptors,
  type CallHandler,
  type NestInterceptor,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { FileInterceptor } from '@nestjs/platform-express';
import {
  PROJECT_UPLOAD_FIELD,
  type CreateUploadResponse,
  type IncognitoAskRequest,
  type IncognitoSessionResponse,
  type StreamEvent,
} from '@polder-ai/shared-types';
import type { NextFunction, Request, Response } from 'express';
import type { Observable, Subscription } from 'rxjs';

import { AccessPolicyService } from '../access/access-policy.service';
import {
  type TrustedRequestPolicy,
  trustedRequestInput,
  trustedRequestPolicy,
  untrustedReason,
} from '../admin/trusted-request.guard';
import { AskRequestValidationError, invalidRequestBody, parseAskRequest } from '../ask/ask.dto';
import { conversationPickUnavailable } from '../commands/source-picks';
import { requestIdFromHeaders } from '../common/request-context';
import type { UploadFile } from '../documents/documents.controller';
import { forbidden } from '../auth/auth-errors';
import { isLoopbackHost, type PolderConfig } from '../config/configuration';
import { CurrentUser } from '../identity/current-user.decorator';
import {
  ProjectUploadTooLargeFilter,
  UPLOAD_SIZE_CAP,
  projectUploadLimits,
} from '../projects/projects.guards';
import { UploadMemoryInterceptor } from '../projects/upload-budget';

import { servesWebApp } from '../web-app/web-app';

import { IncognitoChatService } from './incognito-chat.service';
import { IncognitoService } from './incognito.service';

/** The fields an incognito question may have. */
const ASK_FIELDS: ReadonlySet<string> = new Set(['question', 'topK', 'picks']);

/** Sets `Cache-Control: no-store` before anything else answers: guards, errors, the stream. */
@Injectable()
export class NoStoreMiddleware implements NestMiddleware {
  use(_req: Request, res: Response, next: NextFunction): void {
    res.setHeader('Cache-Control', 'no-store');
    next();
  }
}

/** 404 `incognito_disabled` while incognito or projects are turned off. */
@Injectable()
export class IncognitoEnabledGuard implements CanActivate {
  constructor(private readonly incognito: IncognitoService) {}

  canActivate(): boolean {
    this.incognito.assertEnabled();
    return true;
  }
}

/**
 * 403 `untrusted_request` for a foreign Host or Origin. The Host rule follows
 * TrustedHostMiddleware (the chat routes' guard): with OIDC sign-in and api.host on a network
 * address, any Host passes (that bind requires TLS). The Origin, when present, must be trusted
 * on every method, GET included, exactly as in TrustedRequestGuard.
 */
@Injectable()
export class IncognitoTrustedRequestGuard implements CanActivate {
  private readonly logger = new Logger(IncognitoTrustedRequestGuard.name);

  /** Fixed at boot, like TrustedHostMiddleware. */
  private readonly policy: TrustedRequestPolicy;

  constructor(cfg: ConfigService) {
    const api = cfg.getOrThrow<PolderConfig['api']>('api');
    const policy = trustedRequestPolicy(cfg, servesWebApp(api.webRoot));
    this.policy = { ...policy, anyHost: policy.oidc && !isLoopbackHost(api.host) };
  }

  canActivate(context: ExecutionContext): boolean {
    const req = context.switchToHttp().getRequest<Request>();
    const reason = untrustedReason(trustedRequestInput(req), this.policy);
    if (reason === null) return true;
    this.logger.warn(`${req.method} ${JSON.stringify(req.path.slice(0, 100))} refused: ${reason}`);
    throw forbidden('untrusted_request', 'Request refused: untrusted Host or Origin');
  }
}

/** The caller's own session, checked before an upload is buffered. */
@Injectable()
export class IncognitoSessionGuard implements CanActivate {
  constructor(private readonly incognito: IncognitoService) {}

  canActivate(context: ExecutionContext): boolean {
    const req = context.switchToHttp().getRequest<Request & { userId?: string }>();
    this.incognito.assertOwned(req.userId ?? '', String(req.params['sid'] ?? ''));
    return true;
  }
}

/** Gives multer the size cap that applies now (the `projects.maxFileSizeMb` setting). */
@Injectable()
export class IncognitoUploadLimitInterceptor implements NestInterceptor {
  constructor(private readonly incognito: IncognitoService) {}

  intercept(context: ExecutionContext, next: CallHandler): Observable<unknown> {
    const req = context.switchToHttp().getRequest<Request & { [UPLOAD_SIZE_CAP]?: number }>();
    req[UPLOAD_SIZE_CAP] = this.incognito.maxFileSizeBytes();
    return next.handle();
  }
}

@UseGuards(IncognitoEnabledGuard, IncognitoTrustedRequestGuard)
@Controller('api/incognito/sessions')
export class IncognitoController {
  constructor(
    private readonly incognito: IncognitoService,
    private readonly chat: IncognitoChatService,
    private readonly policy: AccessPolicyService,
  ) {}

  @Post()
  @HttpCode(201)
  async create(
    @CurrentUser() userId: string,
    @Req() req: Request,
  ): Promise<IncognitoSessionResponse> {
    await this.assertAccess(req);
    const session = await this.incognito.create(userId, { requestId: requestIdFromHeaders(req) });
    return { session };
  }

  @Get(':sid')
  async get(
    @CurrentUser() userId: string,
    @Param('sid') sid: string,
    @Req() req: Request,
  ): Promise<IncognitoSessionResponse> {
    const session = await this.incognito.get(userId, sid, { requestId: requestIdFromHeaders(req) });
    return { session };
  }

  @Post(':sid/heartbeat')
  @HttpCode(200)
  heartbeat(@CurrentUser() userId: string, @Param('sid') sid: string): IncognitoSessionResponse {
    return { session: this.incognito.heartbeat(userId, sid) };
  }

  @Post(':sid/uploads')
  @HttpCode(202)
  @UseGuards(IncognitoSessionGuard)
  @UseFilters(ProjectUploadTooLargeFilter)
  // In this order: the size cap, then the memory budget (#386), before multer reads the body.
  @UseInterceptors(
    IncognitoUploadLimitInterceptor,
    UploadMemoryInterceptor,
    FileInterceptor(PROJECT_UPLOAD_FIELD, {
      limits: projectUploadLimits,
      defParamCharset: 'utf8',
    }),
  )
  async upload(
    @CurrentUser() userId: string,
    @Param('sid') sid: string,
    @UploadedFile() file: UploadFile | undefined,
    @Req() req: Request,
  ): Promise<CreateUploadResponse> {
    await this.assertAccess(req);
    const upload = await this.incognito.upload(
      userId,
      sid,
      file ? { originalName: file.originalname, buffer: file.buffer } : undefined,
      { requestId: requestIdFromHeaders(req) },
    );
    return { upload };
  }

  @Delete(':sid/uploads/:id')
  async removeUpload(
    @CurrentUser() userId: string,
    @Param('sid') sid: string,
    @Param('id') id: string,
    @Req() req: Request,
  ): Promise<IncognitoSessionResponse> {
    const session = await this.incognito.removeUpload(userId, sid, id, {
      requestId: requestIdFromHeaders(req),
    });
    return { session };
  }

  @Post(':sid/end')
  @HttpCode(204)
  async endBeacon(@CurrentUser() userId: string, @Param('sid') sid: string): Promise<void> {
    await this.incognito.end(userId, sid, false);
  }

  @Delete(':sid')
  @HttpCode(204)
  async end(@CurrentUser() userId: string, @Param('sid') sid: string): Promise<void> {
    await this.incognito.end(userId, sid, true);
  }

  @Post(':sid/chat/stream')
  @HttpCode(200)
  async stream(
    @CurrentUser() userId: string,
    @Param('sid') sid: string,
    @Body() body: unknown,
    @Req() req: Request,
    @Res() res: Response,
  ): Promise<void> {
    // Nothing may be written to `res` before these checks: once the SSE headers are out, an
    // error status can no longer be sent.
    const access = await this.policy.forRequest(req);
    this.policy.assertFeature(access, 'localChat', req);
    const ask = parseIncognitoAsk(body);
    const sources = this.policy.resolveSources(access, undefined, req);
    const requestId = requestIdFromHeaders(req);
    if (ask.picks !== undefined) {
      const { uploads } = await this.incognito.get(userId, sid, { requestId });
      if (uploads.length === 0) throw conversationPickUnavailable();
    }
    // After the await above: a session that ended meanwhile is a 404 here.
    const sessionId = this.incognito.sessionForQuestion(userId, sid);

    res.setHeader('content-type', 'text/event-stream');
    res.setHeader('cache-control', 'no-store, no-transform');
    res.setHeader('connection', 'keep-alive');
    res.setHeader('x-accel-buffering', 'no');
    res.flushHeaders?.();

    let sub: Subscription | undefined;
    const onClose = (): void => {
      sub?.unsubscribe();
    };
    // The response's `close`, not the request's: that one fires once the body has been read.
    res.on('close', onClose);
    const events: Observable<StreamEvent> = this.chat.stream(ask, requestId, {
      sessionId,
      userId,
      sources,
    });
    sub = events.subscribe({
      next: (evt: StreamEvent) => {
        res.write(`event: ${evt.type === 'phase' ? evt.phase : evt.type}\n`);
        res.write(`data: ${JSON.stringify(evt)}\n\n`);
      },
      error: () => {
        const fatal: StreamEvent = {
          type: 'error',
          source: 'fatal',
          code: 'stream_failed',
          message: 'The question could not be answered.',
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
    // A client that left during the checks above fired `close` before the listener.
    if (res.destroyed) sub.unsubscribe();
  }

  /** Starting a session, adding a file: the `localChat` and `documents` features. */
  private async assertAccess(req: Request): Promise<void> {
    const access = await this.policy.forRequest(req);
    this.policy.assertFeature(access, 'localChat', req);
    this.policy.assertFeature(access, 'documents', req);
  }
}

/**
 * The body of an incognito question: `question`, `topK` and `picks` only, checked like
 * AskRequest; `picks` can only hold `conversation`, because no agent is a known pick here.
 * Any other field (`threadId`, `projectId`, `sources`, …) is a 400 `invalid_request`: an
 * incognito question names no thread and no project.
 */
export function parseIncognitoAsk(body: unknown): IncognitoAskRequest {
  if (typeof body !== 'object' || body === null || Array.isArray(body)) {
    throw new BadRequestException(
      invalidRequestBody({ field: 'body', message: 'The body must be a JSON object.' }),
    );
  }
  for (const key of Object.keys(body)) {
    if (!ASK_FIELDS.has(key)) {
      throw new BadRequestException(
        invalidRequestBody({
          field: key,
          message: 'An incognito question takes `question`, `topK` and `picks` only.',
        }),
      );
    }
  }
  try {
    const parsed = parseAskRequest(body, { conversationPick: true });
    return {
      question: parsed.question,
      ...(parsed.topK !== undefined && { topK: parsed.topK }),
      ...(parsed.picks !== undefined && { picks: parsed.picks }),
    };
  } catch (err) {
    if (err instanceof AskRequestValidationError) {
      throw new BadRequestException(invalidRequestBody(err));
    }
    throw err;
  }
}
