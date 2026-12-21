/**
 * DocumentsModule — wires the document-tools service proxy:
 *   - DOCUMENT_TOOLS_CONFIG provider sourced from the config file
 *   - DOCUMENT_TOOLS_AUTH: the bearer token for the service, from POLDER_DOCUMENT_TOOLS_TOKEN
 *     (set by run-all for the gateway and the service only, #120). Null when it is absent or
 *     unusable; that is logged once at boot, without the value. The variable is removed from
 *     the process environment once read, so no child process the gateway starts inherits it.
 *   - DocumentsClient (HTTP client to the service)
 *   - DocumentsService (validation + audit-log + cache)
 *   - DocumentsController (REST surface under /api/documents/**) and
 *     DocumentUploadMemoryInterceptor, which puts the extract upload under the gateway's memory
 *     budget of uploads in flight (#386). The budget (UploadMemoryBudget) comes from
 *     ProjectsModule, so every upload route shares one instance.
 *
 * The global AuthGuard (mounted by AuthModule when SSO is enabled) and
 * the global UserThrottlerGuard apply automatically. Roles and permissions
 * do need a marker: the controller
 * class carries `@RequireFeature('documents')`, which attaches the
 * FeatureGuard, so every `/api/documents/*` route answers a refused user
 * with a 403 AccessDeniedBody. AccessPolicyService comes from the global
 * AccessModule; nothing to import here.
 */

import { Logger, Module } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';

import type { PolderConfig } from '../config/configuration';
import { ProjectsModule } from '../projects/projects.module';

import { DocumentsClient } from './documents.client';
import { DocumentsController, DocumentUploadMemoryInterceptor } from './documents.controller';
import { DocumentsService } from './documents.service';
import {
  DOCUMENT_TOOLS_AUTH,
  DOCUMENT_TOOLS_CONFIG,
  type DocumentToolsAuth,
} from './documents.tokens';

/** The per-run token run-all hands to the gateway and the document-tools service. */
export const DOCUMENT_TOOLS_TOKEN_ENV = 'POLDER_DOCUMENT_TOOLS_TOKEN';

/** The service's token format (polder_sdk.net.valid_llama_key): always a valid header value. */
const TOKEN_PATTERN = /^[A-Za-z0-9._~+/=-]{16,512}$/;

const logger = new Logger('DocumentsModule');

/**
 * The credential for the document-tools service, or null (no usable token: requests then carry
 * none and the service refuses them). Takes POLDER_DOCUMENT_TOOLS_TOKEN out of `env` in any
 * case.
 */
export function documentToolsAuthFactory(
  env: NodeJS.ProcessEnv = process.env,
): DocumentToolsAuth | null {
  const token = (env[DOCUMENT_TOOLS_TOKEN_ENV] ?? '').trim();
  delete env[DOCUMENT_TOOLS_TOKEN_ENV];
  if (!TOKEN_PATTERN.test(token)) {
    const problem = token === '' ? 'is not set' : 'is not a valid token';
    logger.warn(
      `${DOCUMENT_TOOLS_TOKEN_ENV} ${problem}: the document-tools service will refuse the ` +
        "gateway's requests (start Polder with run-all, which sets it)",
    );
    return null;
  }
  const value = `Bearer ${token}`;
  return Object.freeze({ header: (): string => value });
}

@Module({
  imports: [ConfigModule, ProjectsModule],
  providers: [
    {
      provide: DOCUMENT_TOOLS_CONFIG,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) =>
        cfg.getOrThrow<PolderConfig['documentTools']>('documentTools'),
    },
    {
      provide: DOCUMENT_TOOLS_AUTH,
      useFactory: () => documentToolsAuthFactory(),
    },
    DocumentsClient,
    DocumentsService,
    DocumentUploadMemoryInterceptor,
  ],
  controllers: [DocumentsController],
  exports: [DocumentsService],
})
export class DocumentsModule {}
