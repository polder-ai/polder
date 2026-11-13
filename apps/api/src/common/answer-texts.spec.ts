/**
 * Tests for the gateway's fixed answer texts: the languages are fusion's, every code has a text
 * in every language, the `no_results` text matches fusion's abstain answer, and the provider
 * reads `language` from the config.
 */

import { readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import { ANSWER_CODES } from '@polder-ai/shared-types';
import * as yaml from 'js-yaml';

import { answerText, GATEWAY_LANGUAGE, isLanguage, LANGUAGES } from './answer-texts';
import { gatewayLanguageProvider } from './gateway-language.provider';

const FUSION_LOCALES = resolve(
  __dirname,
  '..',
  '..',
  '..',
  '..',
  'services',
  'fusion',
  'src',
  'polder_fusion',
  'locales',
);

/** fusion.answers.abstain from fusion's catalog for `language`. */
function fusionAbstain(language: string): string {
  const catalog = yaml.load(
    readFileSync(resolve(FUSION_LOCALES, language, 'fusion.yaml'), 'utf-8'),
  ) as { fusion: { answers: { abstain: string } } };
  return catalog.fusion.answers.abstain.trim();
}

describe('LANGUAGES', () => {
  it('are the languages fusion ships a catalog for', () => {
    const fusionLanguages = readdirSync(FUSION_LOCALES, { withFileTypes: true })
      .filter((entry) => entry.isDirectory())
      .map((entry) => entry.name)
      .sort();
    expect([...LANGUAGES].sort()).toEqual(fusionLanguages);
  });
});

describe('answerText()', () => {
  it.each(LANGUAGES.flatMap((language) => ANSWER_CODES.map((code) => [language, code] as const)))(
    'has a %s text for %s',
    (language, code) => {
      expect(answerText(code, language).trim()).not.toBe('');
    },
  );

  it('writes no_results in English and Dutch', () => {
    expect(answerText('no_results', 'en')).toBe('No information found in the sources.');
    expect(answerText('no_results', 'nl')).toBe('Geen informatie gevonden in de bronnen.');
  });

  it.each(LANGUAGES)('matches fusion’s abstain answer in %s', (language) => {
    expect(answerText('no_results', language)).toBe(fusionAbstain(language));
  });
});

describe('isLanguage()', () => {
  it('accepts the supported languages only', () => {
    expect(isLanguage('en')).toBe(true);
    expect(isLanguage('nl')).toBe(true);
    expect(isLanguage('de')).toBe(false);
    expect(isLanguage(undefined)).toBe(false);
  });
});

describe('gatewayLanguageProvider', () => {
  it('provides the top-level language of the config', async () => {
    const moduleRef = await Test.createTestingModule({
      imports: [ConfigModule.forRoot({ ignoreEnvFile: true, load: [() => ({ language: 'nl' })] })],
      providers: [gatewayLanguageProvider],
    }).compile();
    expect(moduleRef.get(GATEWAY_LANGUAGE)).toBe('nl');
  });
});
