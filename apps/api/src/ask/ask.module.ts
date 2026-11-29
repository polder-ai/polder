/**
 * Ask module — wires the controller and service together with its
 * gateway, rerank, fusion, threads and projects dependencies.
 */

import { Module } from '@nestjs/common';

import { gatewayAssistantProvider } from '../common/gateway-assistant.provider';
import { gatewayLanguageProvider } from '../common/gateway-language.provider';
import { GatewayModule } from '../gateway/gateway.module';
import { FusionModule } from '../fusion/fusion.module';
import { ProjectsModule } from '../projects/projects.module';
import { RerankModule } from '../rerank/rerank.module';
import { ThreadsModule } from '../threads/threads.module';

import { AskController } from './ask.controller';
import { AskService } from './ask.service';

@Module({
  imports: [GatewayModule, FusionModule, RerankModule, ThreadsModule, ProjectsModule],
  controllers: [AskController],
  providers: [AskService, gatewayLanguageProvider, gatewayAssistantProvider],
})
export class AskModule {}
