/**
 * Wiring test for FusionModule (issue #124): the language an admin saves in the runtime
 * settings reaches the request to fusion through the module's own providers, not only through a
 * hand-built FusionService.
 */

import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { Snippet } from '@polder-ai/shared-types';

import { SettingsService } from '../settings/settings.service';
import { settingsHarness, TEST_ACTOR } from '../settings/settings.test-utils';

import { FusionClient } from './fusion.client';
import { FusionModule } from './fusion.module';
import { FusionService } from './fusion.service';
import { FUSION_CONFIG } from './fusion.tokens';

const snippets: Snippet[] = [
  {
    id: 'conf-1',
    source: 'confluence',
    title: 't',
    url: 'https://wiki.example.test/x',
    score: 1,
    text: 'x',
    metadata: {},
  },
];

/** Stands in for the global SettingsModule, which the gateway imports once at the root. */
class SettingsStubModule {}

describe('FusionModule', () => {
  it('sends the language an admin saved, and none before', async () => {
    const h = await settingsHarness({ language: 'en' });
    try {
      const synthesize = jest.fn().mockResolvedValue({ answer: 'a', citations: [] });
      const moduleRef = await Test.createTestingModule({
        imports: [
          ConfigModule.forRoot({ isGlobal: true, ignoreEnvFile: true, load: [() => h.config] }),
          {
            global: true,
            module: SettingsStubModule,
            providers: [{ provide: SettingsService, useValue: h.service }],
            exports: [SettingsService],
          },
          FusionModule,
        ],
      })
        .overrideProvider(FUSION_CONFIG)
        .useValue({})
        .overrideProvider(FusionClient)
        .useValue({ synthesize })
        .compile();
      const fusion = moduleRef.get(FusionService);

      await fusion.synthesize('q', snippets);
      await h.service.update({ language: 'nl' }, TEST_ACTOR);
      await fusion.synthesize('q', snippets);

      const languages = synthesize.mock.calls.map(
        (call) => (call[0] as { language?: unknown }).language,
      );
      expect(languages).toEqual([undefined, 'nl']);
    } finally {
      await h.ds.destroy();
    }
  });
});
