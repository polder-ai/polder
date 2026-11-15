/**
 * SettingsPageComponent — Administration → Settings (ADR 0011): product name,
 * the four brand colours (native colour inputs), the assistant's name and
 * gender, and the language of the gateway's own answers.
 *
 * Loads GET /api/settings; Save sends only the fields that changed (PUT,
 * a partial update), then applies the new branding at once and reloads the
 * capabilities, so the assistant's name in the chat follows. A 400 shows the
 * API's reason under each rejected field. With `settings.locked` in
 * polder.yaml every field is read-only and a note says why.
 *
 * In single-user mode (the capabilities say `admin`) the page offers "Sign out": POST
 * /admin/logout ends every admin session on the gateway and clears this browser's cookie;
 * then the app returns to the chat.
 *
 * Texts refer to the assistant by name only, never by a pronoun.
 */

import { Component, computed, inject, signal } from '@angular/core';
import { Router } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';
import {
  APP_LANGUAGES,
  ASSISTANT_GENDERS,
  type AppSettingKey,
  type AppSettings,
  type AppSettingsResponse,
  type AppSettingsUpdate,
} from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { AppSettingsError, AppSettingsService } from '../../services/app-settings.service';
import { BrandingService } from '../../services/branding.service';
import { CapabilitiesService } from '../../services/capabilities.service';

type Values = Record<AppSettingKey, string>;

const COLOR_KEYS = [
  'branding.colors.light.accent',
  'branding.colors.light.secondary',
  'branding.colors.dark.accent',
  'branding.colors.dark.secondary',
] as const satisfies readonly AppSettingKey[];

/** The translation key suffix of each colour field. */
const COLOR_LABELS: Record<(typeof COLOR_KEYS)[number], string> = {
  'branding.colors.light.accent': 'lightAccent',
  'branding.colors.light.secondary': 'lightSecondary',
  'branding.colors.dark.accent': 'darkAccent',
  'branding.colors.dark.secondary': 'darkSecondary',
};

/** The flat key → value view of the nested settings. */
export function flatSettings(s: AppSettings): Values {
  return {
    'branding.productName': s.branding.productName,
    'branding.colors.light.accent': s.branding.colors.light.accent,
    'branding.colors.light.secondary': s.branding.colors.light.secondary,
    'branding.colors.dark.accent': s.branding.colors.dark.accent,
    'branding.colors.dark.secondary': s.branding.colors.dark.secondary,
    'assistant.name': s.assistant.name,
    'assistant.gender': s.assistant.gender,
    language: s.language,
  };
}

/** The keys whose value differs from `saved`, as a PUT body. */
export function changedSettings(saved: Values, edited: Values): AppSettingsUpdate {
  const body: AppSettingsUpdate = {};
  for (const key of Object.keys(edited) as AppSettingKey[]) {
    if (edited[key] !== saved[key]) body[key] = edited[key];
  }
  return body;
}

@Component({
  selector: 'pl-settings',
  imports: [TranslocoPipe, I18nTextPipe],
  template: `
    <div class="page">
      <h1>{{ 'admin.settings.title' | transloco }}</h1>

      @if (loadError(); as err) {
        <div class="banner banner-error" role="alert" data-testid="settings-load-error">
          {{ err | plText }}
        </div>
      }

      @if (values(); as v) {
        @if (locked()) {
          <div class="banner banner-warn" data-testid="settings-locked">
            {{ 'admin.settings.locked' | transloco }}
          </div>
        }

        <form (submit)="$event.preventDefault(); save()" novalidate>
          <fieldset [disabled]="locked() || saving()">
            <legend>{{ 'admin.settings.branding' | transloco }}</legend>
            <label class="field">
              <span>{{ 'admin.settings.productName' | transloco }}</span>
              <input
                type="text"
                name="productName"
                maxlength="60"
                data-testid="productName"
                [value]="v['branding.productName']"
                (input)="set('branding.productName', $event)"
              />
              @if (fieldError('branding.productName'); as e) {
                <small class="field-error">{{ e }}</small>
              }
            </label>
            <div class="colors">
              @for (key of colorKeys; track key) {
                <label class="field color">
                  <span>{{ 'admin.settings.colors.' + colorLabels[key] | transloco }}</span>
                  <span class="color-row">
                    <input
                      type="color"
                      [attr.data-testid]="key"
                      [value]="v[key]"
                      (input)="set(key, $event)"
                    />
                    <code>{{ v[key] }}</code>
                  </span>
                  @if (fieldError(key); as e) {
                    <small class="field-error">{{ e }}</small>
                  }
                </label>
              }
            </div>
          </fieldset>

          <fieldset [disabled]="locked() || saving()">
            <legend>{{ 'admin.settings.assistant' | transloco }}</legend>
            <label class="field">
              <span>{{ 'admin.settings.assistantName' | transloco }}</span>
              <input
                type="text"
                name="assistantName"
                maxlength="24"
                data-testid="assistantName"
                [value]="v['assistant.name']"
                (input)="set('assistant.name', $event)"
              />
              @if (fieldError('assistant.name'); as e) {
                <small class="field-error">{{ e }}</small>
              }
            </label>
            <label class="field">
              <span>{{ 'admin.settings.assistantGender' | transloco }}</span>
              <select
                name="assistantGender"
                data-testid="assistantGender"
                (change)="set('assistant.gender', $event)"
              >
                @for (g of genders; track g) {
                  <option [value]="g" [selected]="v['assistant.gender'] === g">
                    {{ 'admin.settings.genders.' + g | transloco }}
                  </option>
                }
              </select>
              <small class="hint">{{ 'admin.settings.genderHint' | transloco }}</small>
            </label>
          </fieldset>

          <fieldset [disabled]="locked() || saving()">
            <legend>{{ 'admin.settings.languageGroup' | transloco }}</legend>
            <label class="field">
              <span>{{ 'admin.settings.language' | transloco }}</span>
              <select name="language" data-testid="language" (change)="set('language', $event)">
                @for (l of languages; track l) {
                  <option [value]="l" [selected]="v['language'] === l">
                    {{ 'admin.settings.languages.' + l | transloco }}
                  </option>
                }
              </select>
              <small class="hint">{{ 'admin.settings.languageHint' | transloco }}</small>
            </label>
          </fieldset>

          @if (!locked()) {
            <div class="actions">
              <button
                type="submit"
                class="primary"
                data-testid="settings-save"
                [disabled]="!dirty() || saving()"
              >
                {{ 'admin.settings.save' | transloco }}
              </button>
              <span class="status" role="status" aria-live="polite">
                @if (savedNotice()) {
                  {{ 'admin.settings.saved' | transloco }}
                }
              </span>
            </div>
          }
          @if (saveError(); as err) {
            <div class="banner banner-error" role="alert" data-testid="settings-save-error">
              {{ err | plText }}
            </div>
          }
        </form>
      }

      @if (localAdmin()) {
        <div class="sign-out">
          <button type="button" data-testid="settings-sign-out" (click)="signOut()">
            {{ 'admin.settings.signOut' | transloco }}
          </button>
          <small class="hint">{{ 'admin.settings.signOutHint' | transloco }}</small>
          @if (signOutError(); as err) {
            <div class="banner banner-error" role="alert">{{ err | plText }}</div>
          }
        </div>
      }
    </div>
  `,
  styles: [
    `
      .page {
        max-width: 640px;
      }
      h1 {
        font-size: 1.2rem;
        margin: 0 0 16px;
      }
      fieldset {
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        padding: 12px 16px 16px;
        margin: 0 0 16px;
      }
      legend {
        font-weight: 600;
        padding: 0 4px;
      }
      .field {
        display: flex;
        flex-direction: column;
        gap: 4px;
        margin-top: 12px;
      }
      .field input[type='text'],
      .field select {
        max-width: 360px;
      }
      .colors {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
        gap: 4px 16px;
      }
      .color-row {
        display: inline-flex;
        align-items: center;
        gap: 8px;
      }
      .hint {
        color: var(--pl-fg-muted);
      }
      .field-error {
        color: var(--pl-danger);
      }
      .sign-out {
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        gap: 6px;
        margin-top: 24px;
        padding-top: 16px;
        border-top: 1px solid var(--pl-border);
      }
      .actions {
        display: flex;
        align-items: center;
        gap: 12px;
      }
      .banner {
        padding: 10px 12px;
        border-radius: 6px;
        margin: 0 0 16px;
      }
      .banner-warn {
        background: var(--pl-accent-special-bg);
        border: 1px solid var(--pl-accent-special-border);
      }
      .banner-error {
        border: 1px solid var(--pl-danger);
        color: var(--pl-danger);
      }
    `,
  ],
})
export class SettingsPageComponent {
  private readonly api = inject(AppSettingsService);
  private readonly branding = inject(BrandingService);
  private readonly capabilities = inject(CapabilitiesService);
  private readonly router = inject(Router);

  /** Single-user mode with the admin cookie: the sign-out applies. */
  protected readonly localAdmin = computed(() => this.capabilities.capabilities().admin === true);
  protected readonly signOutError = signal<I18nText | null>(null);

  protected readonly colorKeys = COLOR_KEYS;
  protected readonly colorLabels = COLOR_LABELS;
  protected readonly genders = ASSISTANT_GENDERS;
  protected readonly languages = APP_LANGUAGES;

  /** What the gateway last said. */
  private readonly stored = signal<Values | null>(null);
  /** The form's current values; null until loaded. */
  protected readonly values = signal<Values | null>(null);
  protected readonly locked = signal(false);
  protected readonly saving = signal(false);
  protected readonly loadError = signal<I18nText | null>(null);
  protected readonly saveError = signal<I18nText | null>(null);
  private readonly fieldErrors = signal<Readonly<Record<string, string>>>({});
  /** True right after a successful save, until the next edit. */
  protected readonly savedNotice = signal(false);

  protected readonly dirty = computed(() => {
    const saved = this.stored();
    const values = this.values();
    return (
      saved !== null && values !== null && Object.keys(changedSettings(saved, values)).length > 0
    );
  });

  constructor() {
    void this.load();
  }

  protected fieldError(key: AppSettingKey): string | null {
    return this.fieldErrors()[key] ?? null;
  }

  protected set(key: AppSettingKey, event: Event): void {
    const value = (event.target as HTMLInputElement | HTMLSelectElement).value;
    this.values.update((v) => (v ? { ...v, [key]: value } : v));
    this.savedNotice.set(false);
  }

  private async load(): Promise<void> {
    try {
      this.show(await this.api.get());
      this.loadError.set(null);
    } catch (err) {
      this.loadError.set(err instanceof AppSettingsError ? err.text : i18nText('errors.unknown'));
    }
  }

  protected async save(): Promise<void> {
    const saved = this.stored();
    const values = this.values();
    if (!saved || !values || this.locked()) return;
    const body = changedSettings(saved, values);
    if (Object.keys(body).length === 0) return;
    this.saving.set(true);
    this.saveError.set(null);
    this.fieldErrors.set({});
    try {
      const res = await this.api.update(body);
      this.show(res);
      this.branding.apply(res.settings.branding);
      this.capabilities.reload();
      this.savedNotice.set(true);
    } catch (err) {
      if (err instanceof AppSettingsError) {
        this.saveError.set(err.text);
        this.fieldErrors.set(err.fieldErrors);
        if (err.code === 'locked') this.locked.set(true);
      } else {
        this.saveError.set(i18nText('errors.unknown'));
      }
    } finally {
      this.saving.set(false);
    }
  }

  /** Ends every admin session on the gateway, then goes back to the chat. */
  protected async signOut(): Promise<void> {
    this.signOutError.set(null);
    try {
      await this.api.signOut();
    } catch (err) {
      this.signOutError.set(
        err instanceof AppSettingsError ? err.text : i18nText('errors.unknown'),
      );
      return;
    }
    this.capabilities.reload();
    await this.router.navigateByUrl('/');
  }

  private show(res: AppSettingsResponse): void {
    const flat = flatSettings(res.settings);
    this.stored.set(flat);
    this.values.set(flat);
    this.locked.set(res.locked);
  }
}
