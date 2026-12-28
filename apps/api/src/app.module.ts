/**
 * Root application module.
 *
 * Wires up:
 *   - ConfigModule (the validated platform config, see config/configuration.ts)
 *   - LoggerModule (pino; level from POLDER_LOG_LEVEL or api.logLevel)
 *   - ThrottlerModule (per-user rate limit from `rateLimit`)
 *   - PersistenceModule (TypeORM DataSource + repositories)
 *   - IdentityModule (cookie/UUID middleware + /api/whoami)
 *   - ThreadsModule (/api/threads CRUD)
 *   - CorrelationIdMiddleware (X-Request-ID propagation)
 *   - HttpsEnforceMiddleware (HTTPS redirect, opt-in via identity.requireHttps)
 *   - WebAppMiddleware (the built web app on the gateway's origin, from api.webRoot)
 *   - TrustedHostMiddleware (Host allow-list and Origin check on every gateway route, against
 *     DNS rebinding and cross-site writes; #53)
 *   - IdentityMiddleware (cookie + UUID + req.userId for downstream use)
 *   - HealthController (/healthz)
 *   - AccessModule (roles and permissions: policy, enforcement helpers, seed)
 *   - SettingsModule (runtime settings, /api/branding, /api/settings, the single-user admin
 *     claim; ADR 0011)
 *   - SetupModule (/api/setup/*: the setup wizard through run-all's control channel; #48)
 *   - ProjectsModule (/api/projects/**: private document collections; ADR 0017)
 *   - IndexStatusModule (/api/index/status: the filesystem agent's indexing progress; #225)
 *   - UploadsModule (/api/uploads/**: admins' uploads into the shared documents folder; ADR 0020)
 *   - IncognitoModule (/api/incognito/**: incognito sessions, kept in memory only; ADR 0020)
 *   - SuggestionsModule (/api/suggestions: topics for the example questions; ADR 0025)
 *   - CommandsModule (/api/commands: the `@` and `/` commands of the chat box; ADR 0030)
 *   - FeedbackModule (/api/feedback and /api/threads/…/feedback: ratings of answers; ADR 0031)
 */

import { MiddlewareConsumer, Module, NestModule } from '@nestjs/common';
import { APP_FILTER, APP_GUARD, APP_INTERCEPTOR } from '@nestjs/core';
import { ConfigModule, ConfigService } from '@nestjs/config';
import { ThrottlerModule } from '@nestjs/throttler';
import { LoggerModule } from 'nestjs-pino';
import type { Request } from 'express';

import { loadConfig, PolderConfig } from './config/configuration';
import { CorrelationIdMiddleware } from './common/correlation-id.middleware';
import {
  LOG_REDACT_CENSOR,
  LOG_REDACT_PATHS,
  logLevelFromEnv,
  redactRequestForLog,
  redactResponseForLog,
} from './common/log-redact';
import { httpLogLevel } from './common/http-log-level';
import { SafeExceptionsFilter } from './common/safe-exceptions.filter';
import { SlowRequestInterceptor } from './common/slow-request.interceptor';
import { TrustedHostMiddleware } from './common/trusted-host.middleware';
import { UserThrottlerGuard } from './common/user-throttler.guard';
import { HealthController } from './health/health.controller';
import { AskModule } from './ask/ask.module';
import { AuthModule } from './auth/auth.module';
import { ChatModule } from './chat/chat.module';
import { CapabilitiesModule } from './capabilities/capabilities.module';
import { PersistenceModule } from './persistence/persistence.module';
import { IdentityModule } from './identity/identity.module';
import { IdentityMiddleware } from './identity/identity.middleware';
import { HttpsEnforceMiddleware } from './identity/https-enforce.middleware';
import { ThreadsModule } from './threads/threads.module';
import { DocumentsModule } from './documents/documents.module';
import { MediaModule } from './media/media.module';
import { AccessModule } from './access/access.module';
import { WebAppMiddleware } from './web-app/web-app.middleware';
import { SettingsModule } from './settings/settings.module';
import { SetupModule } from './setup/setup.module';
import { ProjectsModule } from './projects/projects.module';
import { IndexStatusModule } from './index-status/index-status.module';
import { UploadsModule } from './uploads/uploads.module';
import { IncognitoModule } from './incognito/incognito.module';
import { SuggestionsModule } from './suggestions/suggestions.module';
import { CommandsModule } from './commands/commands.module';
import { FeedbackModule } from './feedback/feedback.module';

// OIDC sign-in is opt-in via identity.keycloak.enabled. When disabled the AuthModule is not
// imported, so the /api/auth/* routes do not exist, no client secret is required, and the
// anonymous UUID-cookie identity is the only identity source (loopback only, see the config).
const _bootCfg = loadConfig();
const authModules = _bootCfg.identity.keycloak?.enabled ? [AuthModule.forRoot()] : [];

@Module({
  imports: [
    ConfigModule.forRoot({
      isGlobal: true,
      load: [() => loadConfig()],
    }),
    LoggerModule.forRootAsync({
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) => {
        const apiCfg = cfg.get<PolderConfig['api']>('api');
        const level = logLevelFromEnv() ?? apiCfg?.logLevel ?? 'info';
        // Optional file-based rotation via pino-roll; off by default
        // (observability.logRotation).
        const rotation = cfg.get<PolderConfig['observability']>('observability')?.logRotation;
        let transport: unknown;
        if (rotation?.enabled) {
          transport = {
            target: 'pino-roll',
            options: {
              file: rotation.file,
              size: rotation.maxSize,
              frequency: rotation.interval,
              limit: { count: rotation.maxFiles },
              mkdir: true,
            },
          };
        } else if (process.env['NODE_ENV'] !== 'production') {
          transport = { target: 'pino-pretty', options: { singleLine: true } };
        }
        return {
          pinoHttp: {
            name: 'polder-api',
            level,
            genReqId: (req) => (req as Request & { id?: string }).id,
            // Successful GET /healthz probes log at debug (the web app polls it); see http-log-level.ts.
            customLogLevel: httpLogLevel,
            // req.remoteAddress is the socket peer: 127.0.0.1 behind a local reverse proxy.
            // Express req.ip honors X-Forwarded-For from loopback only (trust proxy in
            // main.ts): the real client.
            customProps: (req) => ({ clientIp: (req as Request).ip }),
            // Keep the session JWT (cookie header) and API keys out of the log stream. See
            // LOG_REDACT_PATHS for the why.
            redact: {
              paths: [...LOG_REDACT_PATHS],
              censor: LOG_REDACT_CENSOR,
            },
            // The admin sign-in link and OIDC callbacks carry codes in their query, and a redirect
            // repeats a URL in Location: never log them (see log-redact.ts).
            serializers: {
              req: redactRequestForLog,
              res: redactResponseForLog,
            },
            transport: transport as undefined,
          },
        };
      },
    }),
    ThrottlerModule.forRootAsync({
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) => {
        const rl = cfg.get<PolderConfig['rateLimit']>('rateLimit');
        return [{ ttl: rl?.ttl ?? 60_000, limit: rl?.limit ?? 30 }];
      },
    }),
    PersistenceModule.forRoot(),
    AccessModule,
    SettingsModule,
    SetupModule,
    IdentityModule,
    ThreadsModule,
    AskModule,
    ChatModule,
    CapabilitiesModule,
    DocumentsModule,
    MediaModule,
    ProjectsModule,
    IndexStatusModule,
    UploadsModule,
    IncognitoModule,
    SuggestionsModule,
    CommandsModule,
    FeedbackModule,
    ...authModules,
  ],
  controllers: [HealthController],
  providers: [
    // Global rate-limit guard keyed off req.userId rather than the IP.
    { provide: APP_GUARD, useClass: UserThrottlerGuard },
    // Global slow-request observability interceptor.
    { provide: APP_INTERCEPTOR, useClass: SlowRequestInterceptor },
    // An unexpected error is logged as a summary, never whole: it can hold request content (#397).
    { provide: APP_FILTER, useClass: SafeExceptionsFilter },
  ],
})
export class AppModule implements NestModule {
  configure(consumer: MiddlewareConsumer): void {
    // WebAppMiddleware after the HTTPS redirect, and before the identity cookie, which a static
    // file does not need. TrustedHostMiddleware right after it: every request that reaches a
    // gateway route passes the Host and Origin rules before it gets an identity.
    consumer
      .apply(
        HttpsEnforceMiddleware,
        CorrelationIdMiddleware,
        WebAppMiddleware,
        TrustedHostMiddleware,
        IdentityMiddleware,
      )
      .forRoutes('*');
  }
}
