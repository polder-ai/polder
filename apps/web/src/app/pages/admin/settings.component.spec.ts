/**
 * Behaviour spec for `SettingsPageComponent` (Administration → Settings):
 * shows the effective values, sends only what changed, applies the saved
 * branding at once, shows the API's reason under a rejected field, and is
 * read-only with a note when the settings are locked. The brand colours show
 * their contrast checks and a live preview per theme; a failing colour offers
 * the nearest passing tone, and Save refuses (with the reason) while a theme
 * whose colours changed fails. The logo upload is embedded: an upload applies
 * the new logo at once without touching unsaved edits, and its palette
 * proposal fills the colour fields for Save. The largest file size (#307) is
 * sent as a string and resets like a name; the cow (`branding.mascot`) resets with
 * an option of its own. Texts are asserted in English
 * unless a test switches to Dutch; the API is a plain stub (and `fetch` for
 * the logo route); runs zoneless.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';
import { TranslocoService } from '@jsverse/transloco';
import {
  type AppSettingKey,
  type AppSettings,
  type AppSettingsResponse,
  type AppSettingsUpdate,
  LOGO_VARIANTS,
} from '@polder-ai/shared-types';

import { i18nText } from '../../i18n/i18n-text';
import { AppSettingsError, AppSettingsService } from '../../services/app-settings.service';
import { BrandingService } from '../../services/branding.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import { type PaletteColors, checkTheme } from '../../services/palette.util';
import { LOGO_PROCESSOR } from './logo-upload.component';
import type { ProcessedLogo } from './logo.util';
import {
  SettingsPageComponent,
  changedSettings,
  changedThemes,
  flatSettings,
} from './settings.component';

const SETTINGS: AppSettings = {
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
};

const LOGO_ID = 'abcdef0123456789abcdef0123456789';
/** A proposal that passes the gate in both themes (checked in the test that uses it). */
const PROPOSAL: PaletteColors = {
  light: { accent: '#1d4ed8', secondary: '#7c2d12' },
  dark: { accent: '#93c5fd', secondary: '#fdba74' },
};

/** What the canvas work would produce, without a canvas. */
async function processLogoStub(): Promise<ProcessedLogo> {
  const url = 'data:image/png;base64,iVBORw0KGgo=';
  return {
    files: new Map(LOGO_VARIANTS.map((v) => [v, new Blob([v], { type: 'image/png' })])),
    proposal: structuredClone(PROPOSAL),
    previews: { logo: url, favicon: url, maskable: url },
  };
}

/** Picks a file in the embedded logo upload. */
async function chooseLogo(fixture: ComponentFixture<unknown>, el: HTMLElement): Promise<void> {
  const input = q<HTMLInputElement>(el, 'logo-file');
  const file = new File([new Uint8Array([0x89])], 'logo.png', { type: 'image/png' });
  Object.defineProperty(input, 'files', { value: [file], configurable: true });
  input.dispatchEvent(new Event('change'));
  await settle(fixture);
}

function response(patch: Partial<AppSettingsResponse> = {}): AppSettingsResponse {
  return { settings: structuredClone(SETTINGS), overridden: [], locked: false, ...patch };
}

async function settle(fixture: ComponentFixture<unknown>): Promise<void> {
  for (let i = 0; i < 4; i++) {
    await new Promise<void>((resolve) => setTimeout(resolve));
    fixture.detectChanges();
  }
}

function q<T extends HTMLElement>(root: HTMLElement, testId: string): T {
  return root.querySelector<T>(`[data-testid="${testId}"]`) as T;
}

function type(el: HTMLInputElement | HTMLSelectElement, value: string, event = 'input'): void {
  el.value = value;
  el.dispatchEvent(new Event(event));
}

async function setup(
  get: () => Promise<AppSettingsResponse> = async () => response(),
  update: (body: AppSettingsUpdate) => Promise<AppSettingsResponse> = async () => response(),
  localAdmin = false,
) {
  let signOuts = 0;
  const sent: AppSettingsUpdate[] = [];
  const applied: unknown[] = [];
  let reloads = 0;
  TestBed.configureTestingModule({
    imports: [SettingsPageComponent],
    providers: [
      provideZonelessChangeDetection(),
      {
        provide: AppSettingsService,
        useValue: {
          get,
          update: (body: AppSettingsUpdate) => {
            sent.push(body);
            return update(body);
          },
          signOut: async () => {
            signOuts++;
          },
        },
      },
      {
        provide: BrandingService,
        useValue: { name: () => 'Polder AI', apply: (b: unknown) => applied.push(b) },
      },
      { provide: LOGO_PROCESSOR, useValue: processLogoStub },
      {
        provide: CapabilitiesService,
        useValue: {
          reload: () => reloads++,
          capabilities: signal(localAdmin ? { admin: true } : {}).asReadonly(),
        },
      },
      provideRouter([]),
    ],
  });
  const fixture = TestBed.createComponent(SettingsPageComponent);
  fixture.detectChanges();
  await settle(fixture);
  return {
    fixture,
    el: fixture.nativeElement as HTMLElement,
    sent,
    applied,
    reloads: () => reloads,
    signOuts: () => signOuts,
  };
}

/** `#rrggbb` as jsdom serializes a style colour. */
function rgb(hex: string): string {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
  return `rgb(${r}, ${g}, ${b})`;
}

describe('changedThemes', () => {
  it('names the themes whose colours differ', () => {
    const saved = flatSettings(SETTINGS);
    expect(changedThemes(saved, { ...saved, language: 'nl' })).toEqual([]);
    expect(changedThemes(saved, { ...saved, 'branding.colors.dark.secondary': '#ffffff' })).toEqual(
      ['dark'],
    );
  });
});

describe('changedSettings / flatSettings', () => {
  it('names only the keys that differ', () => {
    const saved = flatSettings(SETTINGS);
    expect(changedSettings(saved, saved, [])).toEqual({});
    expect(
      changedSettings(saved, { ...saved, language: 'nl', 'assistant.name': 'Fien' }, []),
    ).toEqual({
      'assistant.name': 'Fien',
      language: 'nl',
    });
  });

  it('sends null for an emptied name with a stored override, never for another key', () => {
    const saved = flatSettings(SETTINGS);
    const overridden: AppSettingKey[] = ['branding.productName', 'assistant.name'];
    expect(
      changedSettings(
        saved,
        { ...saved, 'branding.productName': ' ', 'assistant.name': '' },
        overridden,
      ),
    ).toEqual({ 'branding.productName': null, 'assistant.name': null });
    expect(
      changedSettings(saved, { ...saved, 'branding.colors.dark.accent': '' }, overridden),
    ).toEqual({ 'branding.colors.dark.accent': '' });
  });

  it('sends the file size trimmed, null when emptied with an override, nothing without one', () => {
    const saved = flatSettings(SETTINGS);
    expect(saved['projects.maxFileSizeMb']).toBe('25');
    expect(changedSettings(saved, { ...saved, 'projects.maxFileSizeMb': ' 40 ' }, [])).toEqual({
      'projects.maxFileSizeMb': '40',
    });
    expect(
      changedSettings(saved, { ...saved, 'projects.maxFileSizeMb': '' }, [
        'projects.maxFileSizeMb',
      ]),
    ).toEqual({ 'projects.maxFileSizeMb': null });
    expect(changedSettings(saved, { ...saved, 'projects.maxFileSizeMb': '' }, [])).toEqual({});
  });

  it('leaves an emptied name without a stored override out: nothing to reset', () => {
    const saved = flatSettings(SETTINGS);
    expect(
      changedSettings(saved, { ...saved, 'branding.productName': ' ', 'assistant.name': '' }, []),
    ).toEqual({});
    expect(
      changedSettings(saved, { ...saved, 'branding.productName': '', 'assistant.name': 'Fien' }, [
        'assistant.name',
      ]),
    ).toEqual({ 'assistant.name': 'Fien' });
  });
});

describe('SettingsPageComponent', () => {
  it('shows the effective values, with Save disabled until something changes', async () => {
    const { el } = await setup();
    expect(el.querySelector('h1')?.textContent?.trim()).toBe('Settings');
    expect(q<HTMLInputElement>(el, 'productName').value).toBe('Polder AI');
    expect(q<HTMLInputElement>(el, 'branding.colors.dark.secondary').value).toBe('#e3c26b');
    expect(q<HTMLInputElement>(el, 'assistantName').value).toBe('Berta');
    expect(q<HTMLSelectElement>(el, 'assistantGender').value).toBe('female');
    expect(q<HTMLSelectElement>(el, 'language').value).toBe('en');
    expect(q<HTMLButtonElement>(el, 'settings-save').disabled).toBe(true);
    expect(q(el, 'settings-locked')).toBeNull();
  });

  it('sends only the changed fields, then applies the branding and reloads the capabilities', async () => {
    const saved = response({ overridden: ['branding.productName', 'language'] });
    saved.settings.branding.productName = 'Acme Docs';
    saved.settings.language = 'nl';
    const { fixture, el, sent, applied, reloads } = await setup(undefined, async () => saved);

    type(q<HTMLInputElement>(el, 'productName'), 'Acme Docs');
    type(q<HTMLSelectElement>(el, 'language'), 'nl', 'change');
    fixture.detectChanges();
    q<HTMLButtonElement>(el, 'settings-save').click();
    await settle(fixture);

    expect(sent).toEqual([{ 'branding.productName': 'Acme Docs', language: 'nl' }]);
    expect(applied).toEqual([{ ...saved.settings.branding, logoId: undefined }]);
    expect(reloads()).toBe(1);
    expect(el.textContent).toContain('Saved.');
    expect(q<HTMLButtonElement>(el, 'settings-save').disabled).toBe(true);
  });

  it('applies the saved branding with the uploaded logo’s id', async () => {
    const saved = response({ logoId: LOGO_ID });
    const { fixture, el, applied } = await setup(
      async () => response({ logoId: LOGO_ID }),
      async () => saved,
    );
    type(q<HTMLInputElement>(el, 'productName'), 'Acme Docs');
    fixture.detectChanges();
    q<HTMLButtonElement>(el, 'settings-save').click();
    await settle(fixture);
    expect(applied).toEqual([{ ...saved.settings.branding, logoId: LOGO_ID }]);
  });

  describe('the logo', () => {
    let originalFetch: typeof fetch;
    beforeEach(() => {
      originalFetch = globalThis.fetch;
    });
    afterEach(() => {
      globalThis.fetch = originalFetch;
    });

    it('applies an uploaded logo at once and keeps the unsaved edits', async () => {
      const { fixture, el, applied, sent } = await setup();
      expect(q(el, 'logo-current').textContent).toContain('default Polder logo');
      type(q<HTMLInputElement>(el, 'productName'), 'Acme Docs');
      fixture.detectChanges();
      await chooseLogo(fixture, el);
      globalThis.fetch = (async () =>
        new Response(JSON.stringify(response({ logoId: LOGO_ID })), {
          status: 201,
          headers: { 'Content-Type': 'application/json' },
        })) as typeof fetch;
      q<HTMLButtonElement>(el, 'logo-upload').click();
      await settle(fixture);

      expect(applied).toEqual([{ ...SETTINGS.branding, logoId: LOGO_ID }]);
      expect(sent).toEqual([]);
      expect(q(el, 'logo-current').textContent).toContain('uploaded logo is in use');
      expect(q<HTMLInputElement>(el, 'productName').value).toBe('Acme Docs');
      expect(q<HTMLButtonElement>(el, 'settings-save').disabled).toBe(false);
      expect(q(el, 'logo-reset')).not.toBeNull();
    });

    it('fills the colour fields from the palette proposal; Save sends them', async () => {
      for (const theme of ['light', 'dark'] as const) {
        expect(checkTheme(theme, PROPOSAL[theme]).pass).toBe(true);
      }
      const { fixture, el, sent } = await setup();
      await chooseLogo(fixture, el);
      q<HTMLButtonElement>(el, 'logo-use-proposal').click();
      await settle(fixture);
      expect(q<HTMLInputElement>(el, 'branding.colors.light.accent').value).toBe('#1d4ed8');
      expect(q<HTMLInputElement>(el, 'branding.colors.dark.secondary').value).toBe('#fdba74');
      expect(sent).toEqual([]);

      q<HTMLButtonElement>(el, 'settings-save').click();
      await settle(fixture);
      expect(sent).toEqual([
        {
          'branding.colors.light.accent': '#1d4ed8',
          'branding.colors.light.secondary': '#7c2d12',
          'branding.colors.dark.accent': '#93c5fd',
          'branding.colors.dark.secondary': '#fdba74',
        },
      ]);
    });

    it('is read-only while the settings are locked', async () => {
      const { el } = await setup(async () => response({ locked: true, logoId: LOGO_ID }));
      expect(q<HTMLInputElement>(el, 'logo-file').disabled).toBe(true);
      expect(q(el, 'logo-reset')).toBeNull();
    });
  });

  it('shows the API’s reason under a rejected field, in the language of the page', async () => {
    const { fixture, el } = await setup(undefined, async () => {
      throw new AppSettingsError(400, i18nText('errors.settings.invalid'), 'invalid', {
        'assistant.name': 'must be 1 to 24 characters, got 30: "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"',
        'branding.productName': 'must not contain {{ or }}',
      });
    });
    type(q<HTMLInputElement>(el, 'assistantName'), 'x'.repeat(30));
    type(q<HTMLInputElement>(el, 'productName'), 'A {{ b }}');
    fixture.detectChanges();
    q<HTMLButtonElement>(el, 'settings-save').click();
    await settle(fixture);

    const errors = () =>
      Array.from(el.querySelectorAll('.field-error')).map((e) => e.textContent?.trim());
    expect(q(el, 'settings-save-error').textContent).toContain('Some values are not valid');
    expect(errors()).toEqual(['Do not use { or } twice in a row.', 'Use 1 to 24 characters.']);

    TestBed.inject(TranslocoService).setActiveLang('nl');
    await settle(fixture);
    expect(errors()).toEqual([
      'Gebruik { of } niet twee keer achter elkaar.',
      '1 tot en met 24 tekens',
    ]);
  });

  describe('the largest file size (#307)', () => {
    it('shows the value that applies with the bound and the memory note, and saves a new one', async () => {
      const saved = response({ overridden: ['projects.maxFileSizeMb'] });
      saved.settings.projects.maxFileSizeMb = 40;
      const { fixture, el, sent, reloads } = await setup(undefined, async () => saved);
      const input = q<HTMLInputElement>(el, 'maxFileSizeMb');
      expect(input.value).toBe('25');
      expect(input.type).toBe('number');
      expect(input.getAttribute('max')).toBe('100');
      const hint = el.querySelector(`#${input.getAttribute('aria-describedby')}`)?.textContent;
      expect(hint).toContain('1 to 100');
      expect(hint).toContain('memory');

      type(input, '40');
      fixture.detectChanges();
      q<HTMLButtonElement>(el, 'settings-save').click();
      await settle(fixture);
      expect(sent).toEqual([{ 'projects.maxFileSizeMb': '40' }]);
      expect(input.value).toBe('40');
      // The projects page reads the limit from the capabilities.
      expect(reloads()).toBe(1);
    });

    it('shows the gateway’s reason for a value out of range, in both languages', async () => {
      const { fixture, el } = await setup(undefined, async () => {
        throw new AppSettingsError(400, i18nText('errors.settings.invalid'), 'invalid', {
          'projects.maxFileSizeMb': 'must be a whole number of megabytes from 1 to 100',
        });
      });
      type(q<HTMLInputElement>(el, 'maxFileSizeMb'), '500');
      fixture.detectChanges();
      q<HTMLButtonElement>(el, 'settings-save').click();
      await settle(fixture);
      const error = () => el.querySelector('.field-error')?.textContent?.trim();
      expect(error()).toBe('Use a whole number from 1 to 100.');
      TestBed.inject(TranslocoService).setActiveLang('nl');
      await settle(fixture);
      expect(error()).toBe('Gebruik een heel getal van 1 tot en met 100.');
    });

    it('shows the value that applies again when emptied without an override', async () => {
      const { fixture, el } = await setup();
      const input = q<HTMLInputElement>(el, 'maxFileSizeMb');
      type(input, '');
      fixture.detectChanges();
      expect(q<HTMLButtonElement>(el, 'settings-save').disabled).toBe(true);
      input.dispatchEvent(new Event('blur'));
      fixture.detectChanges();
      expect(input.value).toBe('25');
    });
  });

  it('falls back to a generic text for a reason it does not know', async () => {
    const { fixture, el } = await setup(undefined, async () => {
      throw new AppSettingsError(400, i18nText('errors.settings.invalid'), 'invalid', {
        'assistant.name': 'is a surprise',
      });
    });
    type(q<HTMLInputElement>(el, 'assistantName'), 'Fien');
    fixture.detectChanges();
    q<HTMLButtonElement>(el, 'settings-save').click();
    await settle(fixture);
    expect(el.querySelector('.field-error')?.textContent?.trim()).toBe('This value is not valid.');
  });

  it('sends null for an emptied name, and shows the default the gateway returns', async () => {
    const saved = response({ overridden: ['branding.productName', 'assistant.name'] });
    saved.settings.branding.productName = 'Acme Docs';
    saved.settings.assistant.name = 'Fien';
    const { fixture, el, sent } = await setup(
      async () => saved,
      async () => response(),
    );
    expect(q<HTMLInputElement>(el, 'productName').value).toBe('Acme Docs');

    type(q<HTMLInputElement>(el, 'productName'), '');
    type(q<HTMLInputElement>(el, 'assistantName'), '   ');
    fixture.detectChanges();
    expect(q<HTMLButtonElement>(el, 'settings-save').disabled).toBe(false);
    q<HTMLButtonElement>(el, 'settings-save').click();
    await settle(fixture);

    expect(sent).toEqual([{ 'branding.productName': null, 'assistant.name': null }]);
    expect(q<HTMLInputElement>(el, 'productName').value).toBe('Polder AI');
    expect(q<HTMLInputElement>(el, 'assistantName').value).toBe('Berta');
    expect(el.querySelector('.field-error')).toBeNull();
  });

  it('does not send or mark dirty a blank name without an override, and shows the name again on blur', async () => {
    const { fixture, el, sent } = await setup();
    const productName = q<HTMLInputElement>(el, 'productName');

    type(productName, '');
    fixture.detectChanges();
    expect(q<HTMLButtonElement>(el, 'settings-save').disabled).toBe(true);

    productName.dispatchEvent(new Event('blur'));
    fixture.detectChanges();
    expect(productName.value).toBe('Polder AI');

    // Another edit saves; the blank name is left out of the body.
    type(q<HTMLInputElement>(el, 'assistantName'), '  ');
    type(q<HTMLSelectElement>(el, 'language'), 'nl', 'change');
    fixture.detectChanges();
    q<HTMLButtonElement>(el, 'settings-save').click();
    await settle(fixture);
    expect(sent).toEqual([{ language: 'nl' }]);
    expect(q<HTMLInputElement>(el, 'assistantName').value).toBe('Berta');
  });

  it('keeps a blank name with an override blank on blur until Save resets it', async () => {
    const { fixture, el } = await setup(async () => response({ overridden: ['assistant.name'] }));
    const input = q<HTMLInputElement>(el, 'assistantName');
    type(input, '');
    input.dispatchEvent(new Event('blur'));
    fixture.detectChanges();
    expect(input.value).toBe('');
    expect(q<HTMLButtonElement>(el, 'settings-save').disabled).toBe(false);
  });

  it('is read-only with a note when the settings are locked', async () => {
    const { el } = await setup(async () => response({ locked: true }));
    expect(q(el, 'settings-locked').textContent).toContain('locked in the server configuration');
    expect(q(el, 'settings-save')).toBeNull();
    for (const fieldset of Array.from(el.querySelectorAll('fieldset'))) {
      expect(fieldset.disabled).toBe(true);
    }
  });

  it('says why when the settings cannot be loaded', async () => {
    const { el } = await setup(async () => {
      throw new AppSettingsError(403, i18nText('errors.auth.forbidden.admin_required'));
    });
    expect(q(el, 'settings-load-error').textContent).toContain('admin link');
    expect(q(el, 'productName')).toBeNull();
  });

  describe('the cow on the start screen', () => {
    const options = (el: HTMLElement): string[] =>
      Array.from(q<HTMLSelectElement>(el, 'mascot').options, (o) => o.text.trim());

    it('is sent as a string, and applied at once', async () => {
      const saved = response({ overridden: ['branding.mascot'] });
      saved.settings.branding.mascot = false;
      const { fixture, el, sent, applied } = await setup(undefined, async () => saved);
      expect(q<HTMLSelectElement>(el, 'mascot').value).toBe('true');
      expect(options(el)).toEqual(['Show', 'Hide']);

      type(q<HTMLSelectElement>(el, 'mascot'), 'false', 'change');
      fixture.detectChanges();
      q<HTMLButtonElement>(el, 'settings-save').click();
      await settle(fixture);
      expect(sent).toEqual([{ 'branding.mascot': 'false' }]);
      expect(applied).toEqual([{ ...saved.settings.branding, logoId: undefined }]);
      expect(q<HTMLSelectElement>(el, 'mascot').value).toBe('false');
    });

    it('goes back to the server configuration when it has an override', async () => {
      const stored = response({ overridden: ['branding.mascot'] });
      stored.settings.branding.mascot = false;
      const { fixture, el, sent } = await setup(async () => stored);
      expect(options(el)).toEqual(['Show', 'Hide', 'Use the server configuration']);

      type(q<HTMLSelectElement>(el, 'mascot'), '', 'change');
      fixture.detectChanges();
      q<HTMLButtonElement>(el, 'settings-save').click();
      await settle(fixture);
      expect(sent).toEqual([{ 'branding.mascot': null }]);
      expect(q<HTMLSelectElement>(el, 'mascot').value).toBe('true');
      expect(options(el)).toEqual(['Show', 'Hide']);
    });

    it('is read-only while the settings are locked', async () => {
      const { el } = await setup(async () => response({ locked: true }));
      expect(q(el, 'mascot').closest('fieldset')?.disabled).toBe(true);
    });
  });

  it('names the assistant without a pronoun', async () => {
    const { el } = await setup();
    expect(el.textContent).not.toMatch(/\b(she|he|her|his|him)\b/i);
  });

  it('offers a sign-out only to the single-user admin; it ends the session and goes to the chat', async () => {
    expect(q((await setup()).el, 'settings-sign-out')).toBeNull();
    TestBed.resetTestingModule();

    const { fixture, el, signOuts, reloads } = await setup(undefined, undefined, true);
    expect(el.querySelector('.sign-out .hint')?.textContent).toContain('start Polder AI again');
    const navigate = vi.spyOn(TestBed.inject(Router), 'navigateByUrl').mockResolvedValue(true);
    q<HTMLButtonElement>(el, 'settings-sign-out').click();
    await settle(fixture);
    expect(signOuts()).toBe(1);
    expect(reloads()).toBe(1);
    expect(navigate).toHaveBeenCalledWith('/');
  });
  it('shows "Older Office files" only to the single-user admin (the setup routes exist only there)', async () => {
    expect(q((await setup()).el, 'office')).toBeNull();
    TestBed.resetTestingModule();

    const { el } = await setup(undefined, undefined, true);
    expect(q(el, 'office')).not.toBeNull();
    expect(q(el, 'office').textContent).toContain('Older Office files');
  });

  it('shows the OCR switch only to the single-user admin (#472)', async () => {
    expect(q((await setup()).el, 'ocr')).toBeNull();
    TestBed.resetTestingModule();

    const { el } = await setup(undefined, undefined, true);
    expect(q(el, 'ocr').textContent).toContain('Read scanned documents (OCR)');
  });

  describe('the contrast gate', () => {
    it('lists each colour’s checks with ratios; the default palette passes', async () => {
      const { el } = await setup();
      const checks = q(el, 'checks-branding.colors.light.accent');
      expect(checks.querySelectorAll('li')).toHaveLength(5);
      expect(checks.textContent).toContain('Accent as text on the page: 5.49:1, needs 4.5:1');
      expect(checks.textContent).toContain('Focus ring on the page: 5.49:1, needs 3:1');
      expect(checks.textContent).toContain('passes');
      expect(q(el, 'checks-branding.colors.dark.secondary').textContent).toContain(
        'Secondary color as text on the page: 10.30:1',
      );
      expect(el.querySelector('[data-testid^="fix-"]')).toBeNull();
      expect(el.querySelector('.checks .fail')).toBeNull();
    });

    it('marks a failing colour and replaces it with the nearest passing tone in one click', async () => {
      const { fixture, el } = await setup();
      const input = q<HTMLInputElement>(el, 'branding.colors.light.accent');
      type(input, '#a7c7e7');
      fixture.detectChanges();

      expect(input.getAttribute('aria-invalid')).toBe('true');
      const failed = Array.from(
        q(el, 'checks-branding.colors.light.accent').querySelectorAll('li.fail'),
      ).map((li) => li.getAttribute('data-check'));
      expect(failed).toEqual(['accentOnBg', 'accentOnBgMuted', 'accentOnHover', 'focusRing']);
      const fix = q<HTMLButtonElement>(el, 'fix-branding.colors.light.accent');
      const hex = /#[0-9a-f]{6}/.exec(fix.textContent ?? '')?.[0] as string;
      expect(fix.textContent).toContain('Use the nearest passing tone');
      expect(q(el, 'fix-result-branding.colors.light.accent').textContent).toMatch(
        new RegExp(
          `Accent as text on a highlighted row: 1\\.\\d\\d:1 now, 4\\.\\d\\d:1 with ${hex}`,
        ),
      );

      fix.click();
      fixture.detectChanges();
      expect(input.value).toBe(hex);
      expect(checkTheme('light', { accent: hex, secondary: '#7a5810' }).pass).toBe(true);
      expect(q(el, 'fix-branding.colors.light.accent')).toBeNull();
      expect(q(el, 'preview-light').querySelector('[data-testid="preview-accent"]')).toHaveProperty(
        'style.color',
        rgb(hex),
      );
    });

    it('refuses to save a failing palette and says why; after the fix it saves', async () => {
      const { fixture, el, sent } = await setup();
      type(q<HTMLInputElement>(el, 'branding.colors.dark.secondary'), '#3b3b3b');
      fixture.detectChanges();
      q<HTMLButtonElement>(el, 'settings-save').click();
      await settle(fixture);

      expect(sent).toEqual([]);
      expect(q(el, 'settings-save-error').textContent).toContain(
        'Not saved: some colors are below the WCAG 2.2 AA contrast',
      );

      q<HTMLButtonElement>(el, 'fix-branding.colors.dark.secondary').click();
      fixture.detectChanges();
      expect(q(el, 'settings-save-error')).toBeNull();
      q<HTMLButtonElement>(el, 'settings-save').click();
      await settle(fixture);
      const fixed = sent[0]?.['branding.colors.dark.secondary'] as string;
      expect(fixed).toMatch(/^#[0-9a-f]{6}$/);
      expect(checkTheme('dark', { accent: '#9ad3a9', secondary: fixed }).pass).toBe(true);
    });

    it('lets a name change through while a stored colour fails, as the gateway does', async () => {
      const stored = response();
      stored.settings.branding.colors.dark.secondary = '#3b3b3b';
      const { fixture, el, sent } = await setup(async () => stored);
      expect(q(el, 'fix-branding.colors.dark.secondary')).not.toBeNull();
      type(q<HTMLInputElement>(el, 'productName'), 'Acme Docs');
      fixture.detectChanges();
      q<HTMLButtonElement>(el, 'settings-save').click();
      await settle(fixture);
      expect(sent).toEqual([{ 'branding.productName': 'Acme Docs' }]);
    });

    it('previews both themes: text on the derived page, the accent button and the focus ring', async () => {
      const { fixture, el } = await setup();
      type(q<HTMLInputElement>(el, 'branding.colors.light.accent'), '#1d4ed8');
      fixture.detectChanges();

      const light = q(el, 'preview-light');
      expect(light.getAttribute('aria-label')).toBe('Preview, Light theme');
      expect(light.style.backgroundColor).toBe(rgb('#f8fbfd'));
      const button = light.querySelector<HTMLElement>('[data-testid="preview-button"]')!;
      expect(button.style.backgroundColor).toBe(rgb('#1d4ed8'));
      expect(button.style.color).toBe(rgb('#ffffff'));
      const focus = light.querySelector<HTMLElement>('[data-testid="preview-focus"]')!;
      expect(focus.style.outlineColor).toBe(rgb('#1d4ed8'));

      const dark = q(el, 'preview-dark');
      expect(dark.getAttribute('aria-label')).toBe('Preview, Dark theme');
      expect(dark.style.backgroundColor).toBe(rgb('#111a16'));
    });

    it('labels every control and ties each colour to its checks', async () => {
      const { el } = await setup();
      for (const input of Array.from(el.querySelectorAll<HTMLInputElement>('input'))) {
        const label = el.querySelector(`label[for="${input.id}"]`) ?? input.closest('label');
        expect(label?.textContent?.trim(), input.name || input.id).toBeTruthy();
      }
      const color = q<HTMLInputElement>(el, 'branding.colors.dark.accent');
      expect(el.querySelector(`label[for="${color.id}"]`)?.textContent).toContain(
        'Accent color, dark theme',
      );
      const described = color.getAttribute('aria-describedby') as string;
      expect(el.querySelector(`#${described}`)?.textContent).toContain('Text on an accent button');
    });

    it('speaks Dutch, with Dutch decimals', async () => {
      const { fixture, el } = await setup();
      TestBed.inject(TranslocoService).setActiveLang('nl');
      await settle(fixture);
      expect(q(el, 'checks-branding.colors.light.accent').textContent).toContain(
        'Accent als tekst op de pagina: 5,49:1, minimaal 4,5:1',
      );
      expect(q(el, 'preview-dark').getAttribute('aria-label')).toBe('Voorbeeld, Donker thema');
    });
  });
});
