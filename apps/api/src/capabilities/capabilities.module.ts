/**
 * Capabilities module — single controller. The AccessPolicyService it reads
 * comes from the global AccessModule; the assistant name from the config; the
 * projects capability from ProjectsModule, the uploads one from UploadsModule, the incognito
 * one from IncognitoModule.
 */

import { Module } from '@nestjs/common';

import { gatewayAssistantProvider } from '../common/gateway-assistant.provider';
import { ProjectsModule } from '../projects/projects.module';
import { IncognitoModule } from '../incognito/incognito.module';
import { UploadsModule } from '../uploads/uploads.module';

import { CapabilitiesController } from './capabilities.controller';

@Module({
  imports: [ProjectsModule, UploadsModule, IncognitoModule],
  controllers: [CapabilitiesController],
  providers: [gatewayAssistantProvider],
})
export class CapabilitiesModule {}
