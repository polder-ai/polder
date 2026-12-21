/**
 * Chat module — wires the streaming SSE controller and orchestration service
 * over the existing GatewayModule and FusionModule, plus ProjectsModule for
 * project questions and calculations over a project's documents
 * (CalculationStreamService, #319).
 */

import { Module } from '@nestjs/common';

import { gatewayAssistantProvider } from '../common/gateway-assistant.provider';
import {
  gatewayLanguageProvider,
  savedLanguageProvider,
} from '../common/gateway-language.provider';
import { GatewayModule } from '../gateway/gateway.module';
import { FusionModule } from '../fusion/fusion.module';
import { ProjectsModule } from '../projects/projects.module';
import { RerankModule } from '../rerank/rerank.module';
import { ThreadsModule } from '../threads/threads.module';

import { CalculationStreamService } from './calculation-stream.service';
import { ChatStreamController } from './chat-stream.controller';
import { ChatStreamService } from './chat-stream.service';

@Module({
  imports: [GatewayModule, FusionModule, RerankModule, ThreadsModule, ProjectsModule],
  controllers: [ChatStreamController],
  providers: [
    ChatStreamService,
    CalculationStreamService,
    gatewayLanguageProvider,
    savedLanguageProvider,
    gatewayAssistantProvider,
  ],
})
export class ChatModule {}
