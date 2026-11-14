/**
 * Behaviour spec for `SettingsPageComponent` (Administration → Settings):
 * shows the effective values, sends only what changed, applies the saved
 * branding at once, shows the API's reason under a rejected field, and is
 * read-only with a note when the settings are locked. The brand colours show
 * their contrast checks and a live preview per theme; a failing colour offers
 * the nearest passing tone, and Save refuses (with the reason) while a theme
 * whose colours changed fails. Texts are asserted in English unless a test
 * switches to Dutch; the API is a plain stub; runs zoneless.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';
import { TranslocoService } from '@jsverse/transloco';
import type { AppSettings, AppSettingsResponse, AppSettingsUpdate } from '@polder-ai/shared-types';

import { i18nText } from '../../i18n/i18n-text';
import { AppSettingsError, AppSettingsService } from '../../services/app-settings.service';
import { BrandingService } from '../../services/branding.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import { checkTheme } from '../../services/palette.util';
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
  },
  assistant: { name: 'Berta', gender: 'female' },
  language: 'en',
};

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
      { provide: BrandingService, useValue: { apply: (b: unknown) => applied.push(b) } },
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
    expect(changedSettings(saved, saved)).toEqual({});
    expect(changedSettings(saved, { ...saved, language: 'nl', 'assistant.name': 'Fien' })).toEqual({
      'assistant.name': 'Fien',
      language: 'nl',
    });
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
    expect(applied).toEqual([saved.settings.branding]);
    expect(reloads()).toBe(1);
    expect(el.textContent).toContain('Saved.');
    expect(q<HTMLButtonElement>(el, 'settings-save').disabled).toBe(true);
  });

  it('shows the API’s reason under a rejected field', async () => {
    const { fixture, el } = await setup(undefined, async () => {
      throw new AppSettingsError(400, i18nText('errors.settings.invalid'), 'invalid', {
        'assistant.name': 'must be 1 to 24 characters, got 30',
      });
    });
    type(q<HTMLInputElement>(el, 'assistantName'), 'x'.repeat(30));
    fixture.detectChanges();
    q<HTMLButtonElement>(el, 'settings-save').click();
    await settle(fixture);

    expect(q(el, 'settings-save-error').textContent).toContain('Some values are not valid');
    expect(el.querySelector('.field-error')?.textContent).toContain('must be 1 to 24 characters');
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

  it('names the assistant without a pronoun', async () => {
    const { el } = await setup();
    expect(el.textContent).not.toMatch(/\b(she|he|her|his|him)\b/i);
  });

  it('offers a sign-out only to the single-user admin; it ends the session and goes to the chat', async () => {
    expect(q((await setup()).el, 'settings-sign-out')).toBeNull();
    TestBed.resetTestingModule();

    const { fixture, el, signOuts, reloads } = await setup(undefined, undefined, true);
    const navigate = vi.spyOn(TestBed.inject(Router), 'navigateByUrl').mockResolvedValue(true);
    q<HTMLButtonElement>(el, 'settings-sign-out').click();
    await settle(fixture);
    expect(signOuts()).toBe(1);
    expect(reloads()).toBe(1);
    expect(navigate).toHaveBeenCalledWith('/');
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
