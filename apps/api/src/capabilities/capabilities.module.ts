/**
 * Capabilities module — single controller. The AccessPolicyService it reads
 * comes from the global AccessModule; the assistant name from the config.
 */

import { Module } from '@nestjs/common';

import { gatewayAssistantProvider } from '../common/gateway-assistant.provider';

import { CapabilitiesController } from './capabilities.controller';

@Module({
  controllers: [CapabilitiesController],
  providers: [gatewayAssistantProvider],
})
export class CapabilitiesModule {}
