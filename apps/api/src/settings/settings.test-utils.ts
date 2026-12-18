/**
 * Test helper: a SettingsService on an in-memory database with a validated config built from
 * `raw` (single-user mode unless `raw` says otherwise). Imported only from *.spec.ts files.
 */

import { ConfigService } from '@nestjs/config';
import type { DataSource } from 'typeorm';

import { shippedDiscovery } from '../config/agent-manifests.test-utils';
import { type PolderConfig, validate } from '../config/configuration';
import { AppSettingEntity } from '../persistence/entities/app-setting.entity';
import { createInMemoryDataSource } from '../persistence/test-utils';

import { SettingsService } from './settings.service';

export interface SettingsHarness {
  ds: DataSource;
  config: PolderConfig;
  configService: ConfigService;
  service: SettingsService;
}

/**
 * The validated config of `raw` on top of anonymous single-user mode, with the three built-in
 * agents discovered from the repository's manifests.
 */
export function testConfig(raw: Record<string, unknown> = {}): PolderConfig {
  return validate(
    { identity: { allowAnonymousIdentity: true }, ...raw },
    'dev',
    process.cwd(),
    null,
    null,
    shippedDiscovery(),
  );
}

export async function settingsHarness(raw: Record<string, unknown> = {}): Promise<SettingsHarness> {
  const config = testConfig(raw);
  const ds = await createInMemoryDataSource();
  const configService = new ConfigService(config);
  const service = new SettingsService(configService, ds.getRepository(AppSettingEntity));
  await service.reload();
  return { ds, config, configService, service };
}

export const TEST_ACTOR = { sub: 'admin-1', name: 'admin', requestId: 'req-1' } as const;
