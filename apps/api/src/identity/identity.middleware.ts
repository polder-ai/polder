/**
 * IdentityMiddleware: cookie-based identity for the API.
 *
 * Resolution order:
 *   1. BFF session cookie (when present and valid): req.userId is the OIDC
 *      `sub`, so audit trails carry the stable identity-provider identity.
 *   2. cookie `polder_uid` (identity.cookieName; anonymous UUID identity)
 *   3. header `X-User-Id`
 *   4. mint a fresh UUID v4 and set the cookie
 *
 * The session path requires the SessionService, looked up lazily so
 * deployments without sign-in keep using only the UUID path.
 *
 * When the UUID cookie and header disagree, the cookie wins and we log a
 * WARN so the operator can spot misbehaving clients. When neither is present
 * we set `res.locals.newIdentity = true` so the /api/whoami controller
 * can echo `newIdentity: true` on this same response.
 *
 * Cookie flags:
 *   HttpOnly        — JS cannot read the value
 *   SameSite=Strict — no cross-site requests carry it
 *   Path=/          — sent to the whole API surface
 *   Max-Age         — from identity.cookieMaxAgeMs
 *   Secure          — only when identity.requireHttps is true
 *
 * The user row is upserted lazily: an INSERT OR IGNORE pattern means we
 * don't write on every request, only when the row is missing or when we
 * bump `lastSeenAt`.
 */

import { randomUUID } from 'node:crypto';
import { Inject, Injectable, Logger, NestMiddleware, Optional } from '@nestjs/common';
import { ModuleRef } from '@nestjs/core';
import { ConfigService } from '@nestjs/config';
import type { NextFunction, Request, Response } from 'express';
import { Repository } from 'typeorm';

import type { IdentityConfig } from '../config/configuration';
import { USER_REPOSITORY } from '../persistence/persistence.module';
import { UserEntity } from '../persistence/entities/user.entity';

export const USER_ID_HEADER = 'x-user-id';

@Injectable()
export class IdentityMiddleware implements NestMiddleware {
  private readonly logger = new Logger(IdentityMiddleware.name);
  /**
   * Lazy-resolved SessionService reference. Only present when AuthModule was
   * imported (identity.keycloak.enabled). 'none' after the first lookup
   * means we tried and gave up; `undefined` means we have not tried yet.
   */
  private sessionsResolution: 'session-service-instance' | 'none' | undefined;
  private sessions:
    { verify(token: string): Promise<{ sub: string; authorized?: boolean } | null> } | undefined;

  constructor(
    private readonly cfg: ConfigService,
    @Inject(USER_REPOSITORY)
    private readonly users: Repository<UserEntity>,
    @Optional() private readonly moduleRef?: ModuleRef,
  ) {}

  async use(req: Request, res: Response, next: NextFunction): Promise<void> {
    const identity = this.cfg.get<IdentityConfig>('identity') ?? defaultIdentityConfig();

    // When a valid session cookie is present, prefer it as the identity
    // source so audit trails carry the stable OIDC `sub` instead of the
    // random UUID-cookie value.
    const keycloakSub = await this.resolveKeycloakSub(req, identity);

    const cookieValue = readCookie(req, identity.cookieName);
    const headerValueRaw = req.headers[USER_ID_HEADER];
    const headerValue = Array.isArray(headerValueRaw) ? headerValueRaw[0] : headerValueRaw;

    let userId: string | undefined;
    let mintedNew = false;

    if (keycloakSub) {
      userId = keycloakSub;
    } else if (cookieValue && isUuid(cookieValue)) {
      userId = cookieValue;
      if (headerValue && headerValue !== cookieValue) {
        // Neither value goes into the message: both are the anonymous identity, and pino's
        // redaction only reaches structured fields, not message text.
        this.logger.warn('X-User-Id header does not match the identity cookie; cookie wins');
      }
    } else if (headerValue && isUuid(headerValue)) {
      userId = headerValue;
    } else {
      userId = randomUUID();
      mintedNew = true;
    }

    // Only refresh the UUID cookie when there is NO session; otherwise we'd
    // grow a parallel UUID identity for an already-authenticated user.
    if (!keycloakSub) {
      const cookieParts: string[] = [
        `${identity.cookieName}=${userId}`,
        'HttpOnly',
        'SameSite=Strict',
        'Path=/',
        `Max-Age=${Math.floor(identity.cookieMaxAgeMs / 1000)}`,
      ];
      if (identity.requireHttps) {
        cookieParts.push('Secure');
      }
      res.setHeader('Set-Cookie', cookieParts.join('; '));
    }

    if (mintedNew) {
      res.locals['newIdentity'] = true;
    }

    (req as Request & { userId?: string }).userId = userId;

    try {
      await this.upsertUser(userId);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      this.logger.warn(`identity user upsert failed: ${message}`);
    }

    next();
  }

  /**
   * Resolves the OIDC `sub` from a valid session cookie, or null.
   *
   * Looks up SessionService lazily via ModuleRef on the first request so we
   * don't create a hard module dependency: when AuthModule is not loaded
   * (sign-in disabled) the lookup quietly returns null and we fall back to
   * the UUID identity path.
   */
  private async resolveKeycloakSub(req: Request, identity: IdentityConfig): Promise<string | null> {
    const cookieName = identity.keycloak?.sessionCookieName;
    if (!cookieName) return null;
    const token = readCookie(req, cookieName);
    if (!token) return null;

    if (this.sessionsResolution === undefined) {
      // First call: try to resolve SessionService from the DI container.
      try {
        if (!this.moduleRef) {
          this.sessionsResolution = 'none';
        } else {
          // Lazy-import keeps IdentityModule from gaining a hard build-time
          // dependency on AuthModule, which would break the conditional
          // import in AppModule. A plain `require` rather than `import()`:
          // under `module: nodenext` a dynamic import stays a native ESM
          // import in this CommonJS build, which Jest cannot run.
          const mod: unknown = require('../auth/session.service');
          const SessionServiceClass = (mod as { SessionService?: unknown })['SessionService'];
          if (typeof SessionServiceClass !== 'function') {
            this.sessionsResolution = 'none';
          } else {
            const instance = this.moduleRef.get(SessionServiceClass as never, { strict: false });
            if (instance && typeof (instance as { verify?: unknown }).verify === 'function') {
              this.sessions = instance as {
                verify(token: string): Promise<{ sub: string; authorized?: boolean } | null>;
              };
              this.sessionsResolution = 'session-service-instance';
            } else {
              this.sessionsResolution = 'none';
            }
          }
        }
      } catch {
        this.sessionsResolution = 'none';
      }
    }

    if (!this.sessions) return null;
    const session = await this.sessions.verify(token);
    if (!session) return null;
    // Mirror the AuthGuard's group check. The guard already rejects
    // unauthorized sessions on protected routes, but it short-circuits on
    // @Public ones, and there the middleware is the only thing assigning an
    // identity. Adopting the `sub` of a session that failed the group check
    // would attribute traffic to a user who was denied access.
    if (session.authorized === false) return null;
    return session.sub;
  }

  private async upsertUser(userId: string): Promise<void> {
    const now = Date.now();
    const existing = await this.users.findOne({ where: { id: userId } });
    if (!existing) {
      await this.users.insert({ id: userId, createdAt: now, lastSeenAt: now });
      return;
    }
    // Throttle lastSeenAt bumps to avoid a write per request: only update
    // when the value is older than ~30 seconds. Cheap via a single UPDATE.
    if (now - existing.lastSeenAt > 30_000) {
      await this.users.update({ id: userId }, { lastSeenAt: now });
    }
  }
}

function readCookie(req: Request, name: string): string | undefined {
  const cookies = (req as Request & { cookies?: Record<string, string> }).cookies;
  if (cookies && typeof cookies[name] === 'string') {
    return cookies[name];
  }
  // Fallback: parse the raw cookie header if cookie-parser is not active
  // (e.g. in unit tests that bypass the global middleware chain).
  const raw = req.headers.cookie;
  if (typeof raw !== 'string') {
    return undefined;
  }
  for (const part of raw.split(';')) {
    const [k, ...vals] = part.trim().split('=');
    if (k === name) {
      return vals.join('=');
    }
  }
  return undefined;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
function isUuid(value: string): boolean {
  return UUID_RE.test(value);
}

function defaultIdentityConfig(): IdentityConfig {
  return {
    cookieName: 'polder_uid',
    cookieMaxAgeMs: 31_536_000_000,
    requireHttps: false,
  };
}
