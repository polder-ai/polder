/**
 * Capabilities module — single controller. The AccessPolicyService it reads
 * comes from the global AccessModule; the assistant name from the config; the
 * projects capability from ProjectsModule.
 */

import { Module } from '@nestjs/common';

import { gatewayAssistantProvider } from '../common/gateway-assistant.provider';
import { ProjectsModule } from '../projects/projects.module';

import { CapabilitiesController } from './capabilities.controller';

@Module({
  imports: [ProjectsModule],
  controllers: [CapabilitiesController],
  providers: [gatewayAssistantProvider],
})
export class CapabilitiesModule {}
