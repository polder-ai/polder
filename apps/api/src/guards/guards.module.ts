/** Guards module: one GuardsService, built from the `guards` section of the configuration. */

import { Module } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';

import type { PolderConfig } from '../config/configuration';

import { DEFAULT_GUARDS } from './guards.config';
import { GuardsService } from './guards.service';

@Module({
  imports: [ConfigModule],
  providers: [
    {
      provide: GuardsService,
      inject: [ConfigService],
      useFactory: (cfg: ConfigService) =>
        new GuardsService(cfg.get<PolderConfig['guards']>('guards') ?? DEFAULT_GUARDS),
    },
  ],
  exports: [GuardsService],
})
export class GuardsModule {}
