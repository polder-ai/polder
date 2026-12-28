/**
 * SettingsService: effective value = override ?? polder.yaml ?? default, per-key validation
 * (nothing written unless every key is valid), the lock, the audit row, and the public
 * branding subset.
 */

import { Logger } from '@nestjs/common';

import { AccessAuditEntity } from '../persistence/entities/access-audit.entity';
import { AppSettingEntity } from '../persistence/entities/app-setting.entity';

import { SettingsException } from './settings.errors';
import { type SettingsHarness, settingsHarness, TEST_ACTOR } from './settings.test-utils';

describe('SettingsService', () => {
  let h: SettingsHarness | undefined;

  afterEach(async () => {
    if (h?.ds.isInitialized) await h.ds.destroy();
    h = undefined;
    jest.restoreAllMocks();
  });

  async function rejection(promise: Promise<unknown>): Promise<SettingsException> {
    try {
      await promise;
    } catch (err) {
      if (err instanceof SettingsException) return err;
      throw err;
    }
    throw new Error('expected a SettingsException');
  }

  describe('precedence', () => {
    it('uses the code defaults without polder.yaml values or overrides', async () => {
      h = await settingsHarness();
      expect(h.service.effective()).toEqual({
        branding: {
          productName: 'Polder AI',
          colors: {
            light: { accent: '#2a7354', secondary: '#7a5810' },
            dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
          },
          mascot: true,
        },
        assistant: { name: 'Berta', gender: 'female' },
        language: 'en',
        projects: { maxFileSizeMb: 25 },
        feedback: { enabled: false },
      });
      expect(h.service.snapshot().overridden).toEqual([]);
    });

    it('polder.yaml wins over the default, an override over polder.yaml, null resets it', async () => {
      h = await settingsHarness({
        language: 'nl',
        assistant: { name: 'Fien' },
        branding: { productName: 'Acme' },
      });
      expect(h.service.effective().branding.productName).toBe('Acme');
      expect(h.service.effective().assistant.name).toBe('Fien');

      await h.service.update({ 'branding.productName': 'Acme Docs', language: 'en' }, TEST_ACTOR);
      expect(h.service.effective().branding.productName).toBe('Acme Docs');
      expect(h.service.effective().language).toBe('en');
      expect(h.service.effective().assistant.name).toBe('Fien');
      expect(h.service.snapshot().overridden).toEqual(['branding.productName', 'language']);

      const after = await h.service.update({ 'branding.productName': null }, TEST_ACTOR);
      expect(after.settings.branding.productName).toBe('Acme');
      expect(after.overridden).toEqual(['language']);
    });

    it('keeps the overrides across a restart (reload from the database)', async () => {
      h = await settingsHarness();
      await h.service.update(
        { 'assistant.name': 'Fien', 'branding.colors.dark.accent': '#ABCDEF' },
        TEST_ACTOR,
      );
      const rows = await h.ds.getRepository(AppSettingEntity).find({ order: { key: 'ASC' } });
      expect(rows.map((r) => [r.key, r.value, r.updatedBy])).toEqual([
        ['assistant.name', '"Fien"', 'admin-1'],
        ['branding.colors.dark.accent', '"#abcdef"', 'admin-1'],
      ]);

      await h.service.reload();
      expect(h.service.effective().assistant.name).toBe('Fien');
      expect(h.service.effective().branding.colors.dark.accent).toBe('#abcdef');
    });

    it('skips a stored row with an unknown key or an invalid value, naming the key only', async () => {
      const warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      h = await settingsHarness();
      await h.ds.getRepository(AppSettingEntity).insert([
        { key: 'assistant.name', value: '"<script>"', updatedAt: 1, updatedBy: 'x' },
        { key: 'theme.font', value: '"Comic"', updatedAt: 1, updatedBy: 'x' },
        // A product name saved before #268 refused braces: ignored, the default applies.
        { key: 'branding.productName', value: '"My {{ x }}"', updatedAt: 1, updatedBy: 'x' },
        { key: 'language', value: 'not json', updatedAt: 1, updatedBy: 'x' },
        { key: 'assistant.gender', value: '"neutral"', updatedAt: 1, updatedBy: 'x' },
        // The admin revocation epoch shares the table: skipped silently, never a setting.
        { key: 'admin.sessionEpoch', value: '3', updatedAt: 1, updatedBy: 'local-admin' },
      ]);
      await h.service.reload();
      expect(h.service.effective().assistant).toEqual({ name: 'Berta', gender: 'neutral' });
      expect(h.service.effective().branding.productName).toBe('Polder AI');
      expect(h.service.effective().language).toBe('en');
      const logged = warn.mock.calls.map((c) => String(c[0])).join('\n');
      expect(logged).not.toContain('admin.sessionEpoch');
      expect(logged).toContain('assistant.name');
      expect(logged).toContain('theme.font');
      expect(logged).not.toContain('<script>');
    });
  });

  describe('branding.mascot', () => {
    it('defaults to polder.yaml, an override wins, survives a restart, null resets it', async () => {
      h = await settingsHarness({ branding: { mascot: false } });
      expect(h.service.effective().branding.mascot).toBe(false);
      expect(h.service.branding().mascot).toBe(false);

      const saved = await h.service.update({ 'branding.mascot': 'true' }, TEST_ACTOR);
      expect(saved.settings.branding.mascot).toBe(true);
      expect(saved.overridden).toEqual(['branding.mascot']);
      expect(h.service.branding().mascot).toBe(true);
      const audit = await h.ds.getRepository(AccessAuditEntity).find();
      expect(audit.map((a) => [a.beforeJson, a.afterJson])).toEqual([
        ['{"branding.mascot":"false"}', '{"branding.mascot":"true"}'],
      ]);

      await h.service.reload();
      expect(h.service.effective().branding.mascot).toBe(true);

      const reset = await h.service.update({ 'branding.mascot': null }, TEST_ACTOR);
      expect(reset.settings.branding.mascot).toBe(false);
      expect(reset.overridden).toEqual([]);
    });

    it('takes a JSON boolean too, stored as the string', async () => {
      h = await settingsHarness();
      const saved = await h.service.update({ 'branding.mascot': false }, TEST_ACTOR);
      expect(saved.settings.branding.mascot).toBe(false);
      const rows = await h.ds.getRepository(AppSettingEntity).find();
      expect(rows.map((r) => [r.key, r.value])).toEqual([['branding.mascot', '"false"']]);
    });

    it.each(['yes', '', 'TRUE', 1, 0, {}, ['true']])('refuses %j', async (value) => {
      h = await settingsHarness();
      const err = await rejection(h.service.update({ 'branding.mascot': value }, TEST_ACTOR));
      expect(err.body.fieldErrors).toEqual({ 'branding.mascot': 'must be true or false' });
      expect(h.service.effective().branding.mascot).toBe(true);
    });
  });

  describe('feedback.enabled (#299)', () => {
    it('is off by default; an override wins, is audited, and null resets it', async () => {
      h = await settingsHarness();
      expect(h.service.effective().feedback.enabled).toBe(false);

      const saved = await h.service.update({ 'feedback.enabled': 'true' }, TEST_ACTOR);
      expect(saved.settings.feedback.enabled).toBe(true);
      expect(saved.overridden).toEqual(['feedback.enabled']);
      const audit = await h.ds.getRepository(AccessAuditEntity).find();
      expect(audit.map((a) => [a.beforeJson, a.afterJson])).toEqual([
        ['{"feedback.enabled":"false"}', '{"feedback.enabled":"true"}'],
      ]);

      const reset = await h.service.update({ 'feedback.enabled': null }, TEST_ACTOR);
      expect(reset.settings.feedback.enabled).toBe(false);
    });

    it('takes its default from polder.yaml, and only true or false', async () => {
      h = await settingsHarness({ feedback: { enabled: true } });
      expect(h.service.effective().feedback.enabled).toBe(true);
      const err = await rejection(h.service.update({ 'feedback.enabled': 'on' }, TEST_ACTOR));
      expect(err.body.fieldErrors).toEqual({ 'feedback.enabled': 'must be true or false' });
    });
  });

  describe('projects.maxFileSizeMb (#307)', () => {
    it('defaults to polder.yaml, an override wins, survives a restart, null resets it', async () => {
      h = await settingsHarness({ projects: { maxFileSizeMb: 30 } });
      expect(h.service.effective().projects.maxFileSizeMb).toBe(30);

      const saved = await h.service.update({ 'projects.maxFileSizeMb': ' 60 ' }, TEST_ACTOR);
      expect(saved.settings.projects.maxFileSizeMb).toBe(60);
      expect(saved.overridden).toEqual(['projects.maxFileSizeMb']);
      const rows = await h.ds.getRepository(AppSettingEntity).find();
      expect(rows.map((r) => [r.key, r.value])).toEqual([['projects.maxFileSizeMb', '"60"']]);
      const audit = await h.ds.getRepository(AccessAuditEntity).find();
      expect(audit.map((a) => [a.beforeJson, a.afterJson])).toEqual([
        ['{"projects.maxFileSizeMb":"30"}', '{"projects.maxFileSizeMb":"60"}'],
      ]);

      await h.service.reload();
      expect(h.service.effective().projects.maxFileSizeMb).toBe(60);

      const reset = await h.service.update({ 'projects.maxFileSizeMb': null }, TEST_ACTOR);
      expect(reset.settings.projects.maxFileSizeMb).toBe(30);
    });

    it('takes whole megabytes from 1 to 100, as a string or a JSON integer', async () => {
      h = await settingsHarness();
      for (const [raw, expected] of [
        ['1', 1],
        [100, 100],
        ['007', 7],
      ] as const) {
        const res = await h.service.update({ 'projects.maxFileSizeMb': raw }, TEST_ACTOR);
        expect(res.settings.projects.maxFileSizeMb).toBe(expected);
      }
    });

    it.each([['0'], ['101'], ['25.5'], ['-5'], ['1e2'], [''], ['25 MB'], [true], [101], [2.5]])(
      'refuses %j with a reason that names the range, and writes nothing',
      async (raw) => {
        h = await settingsHarness();
        const err = await rejection(
          h.service.update({ 'projects.maxFileSizeMb': raw }, TEST_ACTOR),
        );
        expect(err.getStatus()).toBe(400);
        expect(err.body.fieldErrors).toEqual({
          'projects.maxFileSizeMb': 'must be a whole number of megabytes from 1 to 100',
        });
        expect(await h.ds.getRepository(AppSettingEntity).count()).toBe(0);
      },
    );

    it('skips a stored value above the ceiling: polder.yaml applies again', async () => {
      jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      h = await settingsHarness();
      await h.ds
        .getRepository(AppSettingEntity)
        .insert([{ key: 'projects.maxFileSizeMb', value: '"500"', updatedAt: 1, updatedBy: 'x' }]);
      await h.service.reload();
      expect(h.service.effective().projects.maxFileSizeMb).toBe(25);
    });
  });

  describe('validation', () => {
    it('answers 400 with an error per bad key and writes nothing', async () => {
      h = await settingsHarness();
      const err = await rejection(
        h.service.update(
          {
            'branding.productName': 'Ok',
            'branding.colors.light.accent': 'green',
            'assistant.name': 'Ber\nta',
            'assistant.gender': 'other',
            language: 'de',
            'branding.logo': 'x.svg',
          },
          TEST_ACTOR,
        ),
      );
      expect(err.getStatus()).toBe(400);
      expect(err.body.code).toBe('invalid');
      expect(Object.keys(err.body.fieldErrors ?? {}).sort()).toEqual([
        'assistant.gender',
        'assistant.name',
        'branding.colors.light.accent',
        'branding.logo',
        'language',
      ]);
      expect(await h.ds.getRepository(AppSettingEntity).count()).toBe(0);
      expect(h.service.effective().branding.productName).toBe('Polder AI');
    });

    it.each([
      ['a string', 'language=nl'],
      ['an array', ['language']],
      ['null', null],
      ['an empty object', {}],
    ])('refuses %s as the body', async (_label, body) => {
      h = await settingsHarness();
      const err = await rejection(h.service.update(body, TEST_ACTOR));
      expect(err.getStatus()).toBe(400);
    });

    it('refuses __proto__, constructor and prototype as unknown keys, without touching prototypes', async () => {
      h = await settingsHarness();
      const body = JSON.parse(
        '{"__proto__": {"polluted": true}, "constructor": "x", "prototype": "y", "language": "nl"}',
      ) as unknown;
      const err = await rejection(h.service.update(body, TEST_ACTOR));
      expect(err.getStatus()).toBe(400);
      expect(Object.keys(err.body.fieldErrors ?? {}).sort()).toEqual([
        '__proto__',
        'constructor',
        'prototype',
      ]);
      expect(Object.getPrototypeOf(err.body.fieldErrors)).toBe(Object.prototype);
      expect(({} as Record<string, unknown>)['polluted']).toBeUndefined();
      expect(h.service.effective().language).toBe('en');
    });

    it('refuses an update that changes nothing: no transaction, no audit row', async () => {
      h = await settingsHarness();
      await h.service.update({ language: 'nl' }, TEST_ACTOR);
      for (const body of [{ language: 'nl' }, { 'assistant.name': null }]) {
        const err = await rejection(h.service.update(body, TEST_ACTOR));
        expect(err.getStatus()).toBe(400);
        expect(err.body.message).toBe('The body changes nothing');
      }
      expect(await h.ds.getRepository(AccessAuditEntity).count()).toBe(1);
    });

    it('writes and audits only the keys that change', async () => {
      h = await settingsHarness();
      await h.service.update({ language: 'nl' }, TEST_ACTOR);
      await h.service.update({ language: 'nl', 'assistant.name': 'Fien' }, TEST_ACTOR);
      const rows = await h.ds
        .getRepository(AccessAuditEntity)
        .find({ order: { createdAt: 'ASC' } });
      expect(rows.map((r) => r.targetLabel)).toEqual(['language', 'assistant.name']);
    });

    it('refuses colors below the WCAG AA contrast with the ratios, and writes nothing', async () => {
      h = await settingsHarness();
      const err = await rejection(
        h.service.update(
          {
            // Pastel on the light page (1.7:1), saturated blue on the dark one (2.1:1).
            'branding.colors.light.accent': '#a7c7e7',
            'branding.colors.dark.accent': '#0000ff',
          },
          TEST_ACTOR,
        ),
      );
      expect(err.getStatus()).toBe(400);
      expect(err.body.code).toBe('invalid');
      expect(Object.keys(err.body.fieldErrors ?? {}).sort()).toEqual([
        'branding.colors.dark.accent',
        'branding.colors.light.accent',
      ]);
      expect(err.body.fieldErrors?.['branding.colors.light.accent']).toMatch(
        /^fails the WCAG 2\.2 AA contrast in the light theme: 1\.\d\d:1 as text on the page background \(needs 4\.5:1\)/,
      );
      expect(await h.ds.getRepository(AppSettingEntity).count()).toBe(0);
      expect(await h.ds.getRepository(AccessAuditEntity).count()).toBe(0);
      expect(h.service.effective().branding.colors.light.accent).toBe('#2a7354');
    });

    it('checks the whole theme a color change touches, including the stored other color', async () => {
      h = await settingsHarness({
        branding: { colors: { dark: { accent: '#9ad3a9', secondary: '#3b3b3b' } } },
      });
      // The dark secondary of polder.yaml fails, but a name change is not a color change.
      await h.service.update({ 'branding.productName': 'Acme' }, TEST_ACTOR);
      const err = await rejection(
        h.service.update({ 'branding.colors.dark.accent': '#b4d0ff' }, TEST_ACTOR),
      );
      expect(Object.keys(err.body.fieldErrors ?? {})).toEqual(['branding.colors.dark.secondary']);
      // A passing light change leaves the dark theme alone.
      await h.service.update({ 'branding.colors.light.accent': '#1d4ed8' }, TEST_ACTOR);
      expect(h.service.effective().branding.colors.light.accent).toBe('#1d4ed8');
    });

    it('refuses a non-string value', async () => {
      h = await settingsHarness();
      const err = await rejection(h.service.update({ 'branding.productName': 42 }, TEST_ACTOR));
      expect(err.body.fieldErrors).toEqual({
        'branding.productName': 'must be a string, got number',
      });
    });
  });

  it('keeps every change of concurrent updates', async () => {
    h = await settingsHarness();
    await Promise.all([
      h.service.update({ 'assistant.name': 'Fien' }, TEST_ACTOR),
      h.service.update({ language: 'nl' }, TEST_ACTOR),
      h.service.update({ 'branding.productName': 'Acme' }, TEST_ACTOR),
    ]);
    expect(h.service.snapshot().overridden).toEqual([
      'branding.productName',
      'assistant.name',
      'language',
    ]);
  });

  it('settings.locked: every update answers 409 and nothing is written', async () => {
    h = await settingsHarness({ settings: { locked: true } });
    const err = await rejection(h.service.update({ language: 'nl' }, TEST_ACTOR));
    expect(err.getStatus()).toBe(409);
    expect(err.body.code).toBe('locked');
    expect(h.service.snapshot().locked).toBe(true);
    expect(await h.ds.getRepository(AppSettingEntity).count()).toBe(0);
  });

  it('writes one audit row per update with before and after of the changed keys', async () => {
    h = await settingsHarness();
    await h.service.update({ 'assistant.name': 'Fien', language: 'nl' }, TEST_ACTOR);
    const rows = await h.ds.getRepository(AccessAuditEntity).find();
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({
      actorSub: 'admin-1',
      actorName: 'admin',
      action: 'settings.updated',
      targetType: 'settings',
      targetLabel: 'assistant.name,language',
      requestId: 'req-1',
    });
    expect(JSON.parse(rows[0]!.beforeJson)).toEqual({ 'assistant.name': 'Berta', language: 'en' });
    expect(JSON.parse(rows[0]!.afterJson)).toEqual({ 'assistant.name': 'Fien', language: 'nl' });
  });

  it('branding() holds the public fields only', async () => {
    h = await settingsHarness({ assistant: { gender: 'male' } });
    expect(Object.keys(h.service.branding()).sort()).toEqual([
      'assistantName',
      'colors',
      'mascot',
      'productName',
    ]);
    expect(JSON.stringify(h.service.branding())).not.toContain('male');
  });
});
