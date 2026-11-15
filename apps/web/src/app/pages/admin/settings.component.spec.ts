/**
 * Behaviour spec for `SettingsPageComponent` (Administration → Settings):
 * shows the effective values, sends only what changed, applies the saved
 * branding at once, shows the API's reason under a rejected field, and is
 * read-only with a note when the settings are locked. Texts are asserted in
 * English; the API is a plain stub; runs zoneless.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';
import type { AppSettings, AppSettingsResponse, AppSettingsUpdate } from '@polder-ai/shared-types';

import { i18nText } from '../../i18n/i18n-text';
import { AppSettingsError, AppSettingsService } from '../../services/app-settings.service';
import { BrandingService } from '../../services/branding.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import { SettingsPageComponent, changedSettings, flatSettings } from './settings.component';

const SETTINGS: AppSettings = {
  branding: {
    productName: 'Polder AI',
    colors: {
      light: { accent: '#2a7354', secondary: '#a87a12' },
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
});
