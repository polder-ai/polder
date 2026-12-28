/**
 * Tests for the gateway's fixed answer texts: the languages are fusion's, every code has a text
 * in every language, the `no_results` text matches fusion's abstain answer, the provider reads
 * `language` from the config, and the saved-language provider reads only a runtime override.
 */

import { readdirSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { Test } from '@nestjs/testing';
import { ANSWER_CODES, BUILTIN_AGENT_IDS } from '@polder-ai/shared-types';
import * as yaml from 'js-yaml';

import { SettingsService } from '../settings/settings.service';
import { settingsHarness, TEST_ACTOR } from '../settings/settings.test-utils';

import {
  coverageText,
  cutOffText,
  missingSourcesText,
  SOURCE_NAMES,
  sourcesCoverageText,
  foldAnswer,
  isAnswerText,
  stripCoverageNote,
  answerText,
  GATEWAY_LANGUAGE,
  isLanguage,
  type Language,
  LANGUAGES,
  SAVED_LANGUAGE,
} from './answer-texts';
import { gatewayLanguageProvider, savedLanguageProvider } from './gateway-language.provider';
import { readSetting, type SettingSource } from './setting-source';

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

  it('writes identity with the assistant name in English and Dutch', () => {
    expect(answerText('identity', 'en', { name: 'Berta' })).toBe(
      'My name is Berta. I answer questions from your documents and cite the source.',
    );
    expect(answerText('identity', 'nl', { name: 'Berta' })).toBe(
      'Ik heet Berta. Ik beantwoord vragen uit je documenten en noem de bron.',
    );
  });

  it('fills placeholders in one pass and leaves unknown ones alone', () => {
    // A value that looks like a placeholder is not expanded again.
    expect(answerText('identity', 'en', { name: '{name}' })).toMatch(/^My name is \{name\}\. /);
    expect(answerText('identity', 'en')).toMatch(/^My name is \{name\}\. /);
    expect(answerText('no_results', 'en', { name: 'Berta' })).toBe(
      'No information found in the sources.',
    );
  });

  it.each(LANGUAGES)('refers to the assistant by name, never by a pronoun, in %s', (language) => {
    const words = answerText('identity', language, { name: 'X' })
      .toLowerCase()
      .split(/[^a-z]+/);
    for (const pronoun of [
      'she',
      'he',
      'her',
      'his',
      'him',
      'zij',
      'ze',
      'hij',
      'haar',
      'hem',
      'zijn',
    ]) {
      expect(words).not.toContain(pronoun);
    }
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
  it('reads the effective language per call: polder.yaml, then a runtime override', async () => {
    const h = await settingsHarness({ language: 'nl' });
    try {
      const moduleRef = await Test.createTestingModule({
        providers: [{ provide: SettingsService, useValue: h.service }, gatewayLanguageProvider],
      }).compile();
      const language = moduleRef.get<SettingSource<Language>>(GATEWAY_LANGUAGE);
      expect(readSetting(language)).toBe('nl');

      await h.service.update({ language: 'en' }, TEST_ACTOR);
      expect(readSetting(language)).toBe('en');
    } finally {
      await h.ds.destroy();
    }
  });
});

describe('savedLanguageProvider', () => {
  it('reads only a saved language: undefined while polder.yaml applies', async () => {
    const h = await settingsHarness({ language: 'nl' });
    try {
      const moduleRef = await Test.createTestingModule({
        providers: [{ provide: SettingsService, useValue: h.service }, savedLanguageProvider],
      }).compile();
      const saved = moduleRef.get<() => Language | undefined>(SAVED_LANGUAGE);
      expect(saved()).toBeUndefined();

      await h.service.update({ language: 'en' }, TEST_ACTOR);
      expect(saved()).toBe('en');

      await h.service.update({ language: null }, TEST_ACTOR);
      expect(saved()).toBeUndefined();
    } finally {
      await h.ds.destroy();
    }
  });
});

describe('the coverage note (#318)', () => {
  it('is its own paragraph in en and nl, and is stripped again from history', () => {
    expect(coverageText('en', 8, 13)).toBe(
      '\n\nThis answer uses 8 of the 13 documents in this project.',
    );
    expect(coverageText('nl', 8, 13)).toBe(
      '\n\nDit antwoord gebruikt 8 van de 13 documenten in dit project.',
    );
    for (const language of ['en', 'nl'] as const) {
      const answer = `The average is 4.2 [prj-0-1].${coverageText(language, 8, 13)}`;
      expect(stripCoverageNote(answer)).toBe('The average is 4.2 [prj-0-1].');
    }
    // Only a trailing note goes; the same words inside an answer stay.
    const inside = 'This answer uses 8 of the 13 documents in this project. And more.';
    expect(stripCoverageNote(inside)).toBe(inside);
  });

  it('has an All-sources form without a total, singular and plural, also stripped (#418)', () => {
    expect(sourcesCoverageText('en', 5)).toBe(
      '\n\nThis answer uses the 5 best-matching documents; more documents were found.',
    );
    expect(sourcesCoverageText('en', 1)).toBe(
      '\n\nThis answer uses the best-matching document; more documents were found.',
    );
    expect(sourcesCoverageText('nl', 5)).toBe(
      '\n\nDit antwoord gebruikt de 5 best passende documenten; er zijn meer documenten gevonden.',
    );
    expect(sourcesCoverageText('nl', 1)).toBe(
      '\n\nDit antwoord gebruikt het best passende document; er zijn meer documenten gevonden.',
    );
    for (const language of ['en', 'nl'] as const) {
      for (const used of [1, 5]) {
        const answer = `Five reports [jira-1].${sourcesCoverageText(language, used)}`;
        expect(stripCoverageNote(answer)).toBe('Five reports [jira-1].');
      }
    }
  });

  it('has a cut-off note in en and nl that is stripped with a coverage note after it (#447)', () => {
    expect(cutOffText('en')).toBe(
      '\n\nThe answer was cut off at the length limit; ask about fewer documents or use Calculate in a project.',
    );
    expect(cutOffText('nl')).toBe(
      '\n\nHet antwoord is afgebroken bij de lengtegrens; vraag naar minder documenten of ' +
        'gebruik Berekenen in een project.',
    );
    for (const language of ['en', 'nl'] as const) {
      const cut = `Five reports [jira-1], the sec${cutOffText(language)}`;
      expect(stripCoverageNote(cut)).toBe('Five reports [jira-1], the sec');
      expect(stripCoverageNote(`${cut}${coverageText(language, 8, 13)}`)).toBe(
        'Five reports [jira-1], the sec',
      );
      expect(stripCoverageNote(`${cut}${sourcesCoverageText(language, 5)}`)).toBe(
        'Five reports [jira-1], the sec',
      );
    }
  });

  it('names the missing sources in en and nl, and strips that note with the others (#537)', () => {
    const missing = [
      { id: 'filesystem', displayName: 'File shares' },
      { id: 'wiki', displayName: 'Team (wiki) $&' },
    ];
    expect(missingSourcesText('en', missing)).toBe(
      '\n\nCould not use Files and Team (wiki) $&; this answer may be incomplete, and a ' +
        'count or total may be too low.',
    );
    expect(missingSourcesText('nl', missing.slice(0, 1))).toBe(
      '\n\nKon Bestanden niet gebruiken; dit antwoord kan onvolledig zijn, en een aantal of ' +
        'totaal kan te laag zijn.',
    );
    expect(missingSourcesText('en', [{ id: 'constructor' }])).toContain('use constructor;');
    expect(missingSourcesText('en', [{ id: 'conversation' }])).toContain(
      'use the files of this chat;',
    );
    expect(missingSourcesText('nl', [{ id: 'incognito' }])).toContain(
      'Kon de bestanden van deze chat niet gebruiken;',
    );
    expect(missingSourcesText('en', [])).toBe('');
    expect(missingSourcesText('en', undefined)).toBe('');
    for (const language of ['en', 'nl'] as const) {
      const answer =
        'Five reports [jira-1].' +
        cutOffText(language) +
        sourcesCoverageText(language, 5) +
        missingSourcesText(language, missing);
      expect(stripCoverageNote(answer)).toBe('Five reports [jira-1].');
    }
  });

  it.each(LANGUAGES)('uses the names of the web app for the built-in agents (%s)', (language) => {
    const file = resolve(__dirname, '../../../web/public/i18n', language, 'common.json');
    const { sources } = JSON.parse(readFileSync(file, 'utf-8')) as {
      sources: Record<string, string>;
    };
    expect(Object.keys(SOURCE_NAMES[language]).sort()).toEqual([...BUILTIN_AGENT_IDS].sort());
    expect(sources).toMatchObject(SOURCE_NAMES[language]);
  });

  it('treats an empty answer and the nothing-found sentence as no answer', () => {
    for (const language of ['en', 'nl'] as const) {
      expect(isAnswerText('', language)).toBe(false);
      expect(isAnswerText('  \n', language)).toBe(false);
      expect(isAnswerText(answerText('no_results', language), language)).toBe(false);
      expect(isAnswerText('The total is 12.', language)).toBe(true);
    }
  });

  it('matches the nothing-found sentence the way fusion does (#406)', () => {
    for (const language of ['en', 'nl'] as const) {
      const sentence = answerText('no_results', language);
      for (const variant of [
        sentence.toUpperCase(),
        `**${sentence}**`,
        `"${sentence}"`,
        `  _${sentence.replace('.', '')}_ \n`,
        sentence.replace(/ /g, '  \n'),
      ]) {
        expect(isAnswerText(variant, language)).toBe(false);
      }
      // Fusion also accepts the English sentence under any language.
      expect(isAnswerText(answerText('no_results', 'en'), language)).toBe(false);
      expect(isAnswerText(`${sentence} The total is 12.`, language)).toBe(true);
    }
    // The Dutch sentence is no abstention under English, as in fusion.
    expect(isAnswerText(answerText('no_results', 'nl'), 'en')).toBe(true);
    expect(isAnswerText('**', 'en')).toBe(false);
  });

  it('folds an answer as fusion does', () => {
    expect(foldAnswer('  **No  Information\tfound.**  ')).toBe('no information found');
    expect(foldAnswer(`"'_. x ._'"`)).toBe('x');
  });
});
