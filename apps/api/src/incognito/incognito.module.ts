/**
 * IncognitoModule — incognito sessions (ADR 0020, #252): IncognitoService (sessions in memory),
 * IncognitoChatService (questions without persistence), IncognitoController (/api/incognito/**)
 * and its guards, and NoStoreMiddleware on every route of the controller.
 *
 * From ProjectsModule: ProjectsAgentClient (the agent's /ephemeral routes, behind the projects
 * token), PROJECTS_CONFIG, the upload size cap (PROJECT_MAX_FILE_SIZE_MB) and the shared memory
 * budget of uploads in flight (UploadMemoryInterceptor, #386). It never imports ThreadsModule.
 * IncognitoService is exported for the capabilities route.
 */

import { type MiddlewareConsumer, Module, type NestModule } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';

import { gatewayLanguageProvider } from '../common/gateway-language.provider';
import type { PolderConfig } from '../config/configuration';
import { FusionModule } from '../fusion/fusion.module';
import { GatewayModule } from '../gateway/gateway.module';
import { ProjectsModule } from '../projects/projects.module';
import { RerankModule } from '../rerank/rerank.module';

import { IncognitoChatService } from './incognito-chat.service';
import {
  IncognitoController,
  IncognitoEnabledGuard,
  IncognitoSessionGuard,
  IncognitoTrustedRequestGuard,
  IncognitoUploadLimitInterceptor,
  NoStoreMiddleware,
} from './incognito.controller';
import {
  INCOGNITO_CLOCK,
  INCOGNITO_CONFIG,
  INCOGNITO_HISTORY_TURNS,
  IncognitoService,
} from './incognito.service';

@Module({
  imports: [ConfigModule, ProjectsModule, GatewayModule, FusionModule, RerankModule],
  controllers: [IncognitoController],
  providers: [
    {
      provide: INCOGNITO_CONFIG,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService<PolderConfig>) =>
        cfg.get<PolderConfig['incognito']>('incognito'),
    },
    {
      provide: INCOGNITO_HISTORY_TURNS,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService<PolderConfig>) =>
        cfg.get<PolderConfig['threads']>('threads')?.followupContextTurns ?? 1,
    },
    { provide: INCOGNITO_CLOCK, useValue: () => Date.now() },
    gatewayLanguageProvider,
    IncognitoService,
    IncognitoChatService,
    IncognitoEnabledGuard,
    IncognitoSessionGuard,
    IncognitoUploadLimitInterceptor,
    IncognitoTrustedRequestGuard,
  ],
  exports: [IncognitoService],
})
export class IncognitoModule implements NestModule {
  configure(consumer: MiddlewareConsumer): void {
    consumer.apply(NoStoreMiddleware).forRoutes(IncognitoController);
  }
}
