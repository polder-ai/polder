/**
 * Behaviour spec for the wizard's branding step (SetupBrandingComponent): "Skip" ends the step
 * without a request, "Save and continue" sends only what changed and applies it at once, the
 * contrast gate refuses a failing color with its reason (and offers the nearest passing tone),
 * the logo upload is embedded, locked settings only continue, and the largest file size (#307)
 * shows the value that applies and saves a new one. The settings API is a stub.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { AppSettings, AppSettingsResponse, AppSettingsUpdate } from '@polder-ai/shared-types';

import { AppSettingsService } from '../../services/app-settings.service';
import { BrandingService } from '../../services/branding.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import { SetupBrandingComponent } from './setup-branding.component';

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

function type(input: HTMLInputElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event('input'));
}

async function setup(get: () => Promise<AppSettingsResponse> = async () => response()) {
  const sent: AppSettingsUpdate[] = [];
  const applied: unknown[] = [];
  let reloads = 0;
  let done = 0;
  TestBed.configureTestingModule({
    imports: [SetupBrandingComponent],
    providers: [
      provideZonelessChangeDetection(),
      {
        provide: AppSettingsService,
        useValue: {
          get,
          update: async (body: AppSettingsUpdate) => {
            sent.push(body);
            const res = response();
            if (body['branding.productName']) {
              res.settings.branding.productName = body['branding.productName'];
            }
            return res;
          },
        },
      },
      {
        provide: BrandingService,
        useValue: { name: () => 'Polder AI', apply: (b: unknown) => applied.push(b) },
      },
      {
        provide: CapabilitiesService,
        useValue: { reload: () => reloads++, capabilities: signal({}).asReadonly() },
      },
    ],
  });
  const fixture = TestBed.createComponent(SetupBrandingComponent);
  fixture.componentInstance.done.subscribe(() => done++);
  fixture.detectChanges();
  await settle(fixture);
  return {
    fixture,
    el: fixture.nativeElement as HTMLElement,
    sent,
    applied,
    reloads: () => reloads,
    done: () => done,
  };
}

describe('SetupBrandingComponent', () => {
  it('skips without a request', async () => {
    const t = await setup();

    q<HTMLButtonElement>(t.el, 'branding-skip').click();

    expect(t.done()).toBe(1);
    expect(t.sent).toEqual([]);
  });

  it('continues without a request when nothing changed', async () => {
    const t = await setup();

    expect(q(t.el, 'branding-save').textContent).toContain('Continue');
    q<HTMLButtonElement>(t.el, 'branding-save').click();
    await settle(t.fixture);

    expect(t.done()).toBe(1);
    expect(t.sent).toEqual([]);
  });

  it('shows the largest file size that applies, with the bound, and saves a new one', async () => {
    const t = await setup();
    const input = q<HTMLInputElement>(t.el, 'branding-maxFileSizeMb');
    expect(input.value).toBe('25');
    expect(t.el.textContent).toContain('1 to 100');

    type(input, '60');
    t.fixture.detectChanges();
    expect(q(t.el, 'branding-save').textContent).toContain('Save');
    q<HTMLButtonElement>(t.el, 'branding-save').click();
    await settle(t.fixture);

    expect(t.sent).toEqual([{ 'projects.maxFileSizeMb': '60' }]);
    expect(t.reloads()).toBe(1);
    expect(t.done()).toBe(1);
  });

  it('saves only what changed, applies it and continues', async () => {
    const t = await setup();

    type(q<HTMLInputElement>(t.el, 'branding-productName'), 'Acme Answers');
    t.fixture.detectChanges();
    expect(q(t.el, 'branding-save').textContent).toContain('Save and continue');
    q<HTMLButtonElement>(t.el, 'branding-save').click();
    await settle(t.fixture);

    expect(t.sent).toEqual([{ 'branding.productName': 'Acme Answers' }]);
    expect(t.applied).toHaveLength(1);
    expect(t.reloads()).toBe(1);
    expect(t.done()).toBe(1);
  });

  it('leaves a blank name without a stored override out, and shows the name again on blur', async () => {
    const t = await setup();
    const input = q<HTMLInputElement>(t.el, 'branding-productName');

    type(input, '');
    t.fixture.detectChanges();
    input.dispatchEvent(new Event('blur'));
    t.fixture.detectChanges();
    expect(input.value).toBe('Polder AI');

    type(q<HTMLInputElement>(t.el, 'branding-assistantName'), '');
    type(input, ' ');
    t.fixture.detectChanges();
    expect(q(t.el, 'branding-save').textContent).toContain('Continue');
    q<HTMLButtonElement>(t.el, 'branding-save').click();
    await settle(t.fixture);

    expect(t.sent).toEqual([]);
    expect(t.done()).toBe(1);
  });

  it('sends null for a blank name with a stored override', async () => {
    const t = await setup(async () => response({ overridden: ['branding.productName'] }));

    type(q<HTMLInputElement>(t.el, 'branding-productName'), '');
    t.fixture.detectChanges();
    q<HTMLButtonElement>(t.el, 'branding-save').click();
    await settle(t.fixture);

    expect(t.sent).toEqual([{ 'branding.productName': null }]);
    expect(t.done()).toBe(1);
  });

  it('refuses a color below the contrast gate and offers the nearest passing tone', async () => {
    const t = await setup();

    type(q<HTMLInputElement>(t.el, 'branding-branding.colors.light.accent'), '#eeeeee');
    t.fixture.detectChanges();
    q<HTMLButtonElement>(t.el, 'branding-save').click();
    await settle(t.fixture);

    expect(t.sent).toEqual([]);
    expect(t.done()).toBe(0);
    expect(q(t.el, 'branding-save-error').textContent).toContain('WCAG 2.2 AA');

    q<HTMLButtonElement>(t.el, 'branding-fix-branding.colors.light.accent').click();
    t.fixture.detectChanges();
    q<HTMLButtonElement>(t.el, 'branding-save').click();
    await settle(t.fixture);

    expect(t.sent).toHaveLength(1);
    expect(t.done()).toBe(1);
  });

  it('embeds the logo upload and a preview per theme', async () => {
    const t = await setup();

    expect(t.el.querySelector('pl-logo-upload')).not.toBeNull();
    expect(q(t.el, 'preview-light')).not.toBeNull();
    expect(q(t.el, 'preview-dark')).not.toBeNull();
  });

  it('only continues when the settings are locked', async () => {
    const t = await setup(async () => response({ locked: true }));

    expect(q(t.el, 'branding-locked')).not.toBeNull();
    expect(q<HTMLInputElement>(t.el, 'branding-productName').matches(':disabled')).toBe(true);
    q<HTMLButtonElement>(t.el, 'branding-save').click();
    await settle(t.fixture);

    expect(t.sent).toEqual([]);
    expect(t.done()).toBe(1);
  });
});
