/**
 * Slow-request observability interceptor.
 *
 * Wraps every HTTP request and emits a single structured INFO log line
 * "slow request" when the wall-clock duration exceeds the configured
 * threshold (`observability.slowRequestThresholdMs`, default 5000 ms).
 * Threshold = 0 disables the interceptor entirely.
 *
 * Fields emitted (in addition to the standard pino reqId binding):
 *   - requestId   — propagated from CorrelationIdMiddleware
 *   - userId      — from IdentityMiddleware (omitted when not set yet)
 *   - method      — HTTP verb
 *   - url         — originalUrl (path + query string)
 *   - statusCode  — final response status
 *   - durationMs  — wall-clock measured around the handler
 *   - agentLatencies — when the handler attached them to res.locals
 *
 * Streaming SSE handlers (chat-stream) can publish per-agent
 * latencies into `res.locals.agentLatencies` from the terminal `done` payload
 * so the slow-log entry carries the same shape the web app sees.
 *
 * Wired globally via APP_INTERCEPTOR in app.module.ts. Pure observability:
 * never mutates the request or response.
 */

import { CallHandler, ExecutionContext, Injectable, Logger, NestInterceptor } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import type { Request, Response } from 'express';
import type { Observable } from 'rxjs';
import { tap } from 'rxjs/operators';

import type { PolderConfig } from '../config/configuration';

import { redactUrlSecrets } from './log-redact';

export const SLOW_REQUEST_LOG_MESSAGE = 'slow request';

interface ResLocalsWithLatencies {
  agentLatencies?: Record<string, number | null>;
}

@Injectable()
export class SlowRequestInterceptor implements NestInterceptor {
  private readonly logger = new Logger('SlowRequest');
  private readonly thresholdMs: number;

  constructor(cfg: ConfigService) {
    const obs = cfg.get<PolderConfig['observability']>('observability');
    this.thresholdMs =
      typeof obs?.slowRequestThresholdMs === 'number' && obs.slowRequestThresholdMs >= 0
        ? obs.slowRequestThresholdMs
        : 5000;
  }

  intercept(context: ExecutionContext, next: CallHandler): Observable<unknown> {
    if (this.thresholdMs === 0) {
      return next.handle();
    }
    if (context.getType() !== 'http') {
      return next.handle();
    }

    const http = context.switchToHttp();
    const req = http.getRequest<Request & { id?: string; userId?: string }>();
    const res = http.getResponse<Response & { locals?: ResLocalsWithLatencies }>();
    const start = Date.now();

    const finish = (): void => {
      const durationMs = Date.now() - start;
      if (durationMs <= this.thresholdMs) return;
      const fields: Record<string, unknown> = {
        requestId: req.id,
        userId: req.userId,
        method: req.method,
        url: redactUrlSecrets(req.originalUrl ?? req.url),
        statusCode: res.statusCode,
        durationMs,
      };
      const agentLatencies = res.locals?.agentLatencies;
      if (agentLatencies && Object.keys(agentLatencies).length > 0) {
        fields['agentLatencies'] = agentLatencies;
      }
      this.logger.log({ msg: SLOW_REQUEST_LOG_MESSAGE, ...fields });
    };

    return next.handle().pipe(
      tap({
        next: () => finish(),
        error: () => finish(),
      }),
    );
  }
}
