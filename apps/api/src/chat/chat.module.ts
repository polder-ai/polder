/**
 * Chat module — wires the streaming SSE controller and orchestration service
 * over the existing GatewayModule and FusionModule, plus ProjectsModule for
 * project questions.
 */

import { Module } from '@nestjs/common';

import { gatewayAssistantProvider } from '../common/gateway-assistant.provider';
import { gatewayLanguageProvider } from '../common/gateway-language.provider';
import { GatewayModule } from '../gateway/gateway.module';
import { FusionModule } from '../fusion/fusion.module';
import { ProjectsModule } from '../projects/projects.module';
import { RerankModule } from '../rerank/rerank.module';
import { ThreadsModule } from '../threads/threads.module';

import { ChatStreamController } from './chat-stream.controller';
import { ChatStreamService } from './chat-stream.service';

@Module({
  imports: [GatewayModule, FusionModule, RerankModule, ThreadsModule, ProjectsModule],
  controllers: [ChatStreamController],
  providers: [ChatStreamService, gatewayLanguageProvider, gatewayAssistantProvider],
})
export class ChatModule {}
