/**
 * SettingsPageComponent — Administration → Settings (ADR 0011): product name,
 * the logo, the four brand colours (native colour inputs), whether the cow
 * shows on the start screen (`branding.mascot`), the assistant's
 * name and gender, the language of the gateway's own answers, and the largest
 * file a user may upload (`projects.maxFileSizeMb`, #307; the gateway and the
 * filesystem agent both apply it).
 *
 * The logo (ADR 0012) is LogoUploadComponent: it uploads or resets on its
 * own button, apart from Save; the new `logoId` applies at once (favicon,
 * sidebar logo). Its palette proposal fills the four colour fields, which
 * the admin then saves as any other edit.
 *
 * The brand colours pass the contrast gate of ADR 0012 (palette.util.ts):
 * per theme, each colour lists its WCAG checks with the ratios, a failing
 * colour offers the nearest passing tone in one click (with the ratio before
 * and after), and a live preview paints both themes. Save refuses, and says
 * why, while a theme whose colours changed fails a check; the gateway checks
 * the same again.
 *
 * Loads GET /api/settings; Save sends only the fields that changed (PUT,
 * a partial update), then applies the new branding at once and reloads the
 * capabilities, so the assistant's name in the chat follows. A 400 shows the
 * API's reason under each rejected field, in the page's language. An emptied
 * product name, assistant name or file size is sent as null when it has a stored override: the
 * gateway then returns polder.yaml's value or the default. Without an override a blank field is
 * no change, and the value that applies shows again when the field loses focus. The cow is a
 * choice, not a text: with a stored override it has an extra option that resets it the same way. With `settings.locked` in
 * polder.yaml every field is read-only and a note says why.
 *
 * In single-user mode (the capabilities say `admin`) the page also shows "Read scanned documents
 * (OCR)" (OcrSwitchComponent, #472, a setup job as well) and "Older Office files" (OfficeFilesComponent, #239: an installed LibreOffice for .doc and .xls, switched on or off by
 * setup jobs, apart from Save; the setup routes exist only in that mode) and offers "Sign out": POST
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
  PROJECT_MAX_FILE_SIZE_MB_CEILING,
  type AppSettingKey,
  type AppSettings,
  type AppSettingsResponse,
  type AppSettingsUpdate,
} from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { LanguageService } from '../../i18n/language.service';
import {
  AppSettingsError,
  AppSettingsService,
  settingFieldErrors,
} from '../../services/app-settings.service';
import { BrandingService } from '../../services/branding.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import {
  type ContrastCheck,
  type ContrastCheckId,
  PALETTE_ROLES,
  PALETTE_THEMES,
  type PaletteColors,
  type PaletteRole,
  type PaletteTheme,
  type ThemeReport,
  checkTheme,
  colorSettingKey,
  failingChecks,
  formatRatio,
  nearestPassingTone,
} from '../../services/palette.util';
import { LogoUploadComponent } from './logo-upload.component';
import { OcrSwitchComponent } from './ocr-switch.component';
import { OfficeFilesComponent } from './office-files.component';
import { PalettePreviewComponent } from './palette-preview.component';

/** The settings this form edits; the Answer feedback page has the switch of its own. */
type FormKey = Exclude<AppSettingKey, 'feedback.enabled'>;
/** What the form shows, as strings. */
export type SettingsValues = Record<FormKey, string>;
type Values = SettingsValues;

/** The text of a save the contrast gate refused. */
const CONTRAST_BLOCKED = 'admin.settings.contrastBlocked';

type ColorKey =
  | 'branding.colors.light.accent'
  | 'branding.colors.light.secondary'
  | 'branding.colors.dark.accent'
  | 'branding.colors.dark.secondary';

/** The settings key of a brand colour. */
function colorKey(theme: PaletteTheme, role: PaletteRole): ColorKey {
  return colorSettingKey(theme, role) as ColorKey;
}

/** The translation key suffix of a colour field (`admin.settings.colors.*`). */
function colorLabel(theme: PaletteTheme, role: PaletteRole): string {
  return `${theme}${role === 'accent' ? 'Accent' : 'Secondary'}`;
}

/** The nearest passing tone of a failing colour, with its worst check before and after. */
export interface ToneFix {
  hex: string;
  check: ContrastCheckId;
  before: string;
  after: string;
}

/** The contrast reports of both themes for the form's colours. */
export function paletteReports(v: Values): Record<PaletteTheme, ThemeReport> {
  const report = (theme: PaletteTheme): ThemeReport =>
    checkTheme(theme, {
      accent: v[colorKey(theme, 'accent')],
      secondary: v[colorKey(theme, 'secondary')],
    });
  return { light: report('light'), dark: report('dark') };
}

/**
 * The fix for `role` in `report`: null when it passes. Shows the check that
 * misses its minimum by the widest margin, before and with the new tone.
 */
export function toneFix(report: ThemeReport, role: PaletteRole): ToneFix | null {
  const failing = failingChecks(report, role);
  if (failing.length === 0) return null;
  const hex = nearestPassingTone(report.theme, report.colors, role);
  if (hex === null) return null;
  const worst = failing.reduce((a, b) => (b.ratio / b.min < a.ratio / a.min ? b : a));
  const after = checkTheme(report.theme, { ...report.colors, [role]: hex }).checks.find(
    (c) => c.id === worst.id,
  ) as ContrastCheck;
  return {
    hex,
    check: worst.id,
    before: formatRatio(worst.ratio),
    after: formatRatio(after.ratio),
  };
}

/** The themes with a colour that differs from `saved`: the ones the gate applies to. */
export function changedThemes(saved: Values, edited: Values): PaletteTheme[] {
  return PALETTE_THEMES.filter((theme) =>
    PALETTE_ROLES.some((role) => saved[colorKey(theme, role)] !== edited[colorKey(theme, role)]),
  );
}

/** The flat key → value view of the nested settings. */
export function flatSettings(s: AppSettings): Values {
  return {
    'branding.productName': s.branding.productName,
    'branding.colors.light.accent': s.branding.colors.light.accent,
    'branding.colors.light.secondary': s.branding.colors.light.secondary,
    'branding.colors.dark.accent': s.branding.colors.dark.accent,
    'branding.colors.dark.secondary': s.branding.colors.dark.secondary,
    'branding.mascot': String(s.branding.mascot),
    'assistant.name': s.assistant.name,
    'assistant.gender': s.assistant.gender,
    language: s.language,
    'projects.maxFileSizeMb': String(s.projects.maxFileSizeMb),
  };
}

/** The keys that reset to their default when emptied. */
export const RESETTABLE_KEYS = [
  'branding.productName',
  'branding.mascot',
  'assistant.name',
  'projects.maxFileSizeMb',
] as const satisfies readonly FormKey[];
export type ResettableKey = (typeof RESETTABLE_KEYS)[number];

function isResettable(key: FormKey): key is ResettableKey {
  return (RESETTABLE_KEYS as readonly FormKey[]).includes(key);
}

/**
 * The keys whose value differs from `saved`, as a PUT body. An emptied resettable key (blank
 * counts) is null when the key has a stored override (`overridden`): the gateway removes it and
 * returns the default. Without an override there is nothing to reset, and the gateway refuses a
 * null as "the body changes nothing", so a blank field is no change: the key is left out. The
 * file size is sent trimmed; the gateway checks the range.
 */
export function changedSettings(
  saved: Values,
  edited: Values,
  overridden: readonly AppSettingKey[],
): AppSettingsUpdate {
  const body: AppSettingsUpdate = {};
  for (const key of Object.keys(edited) as FormKey[]) {
    if (edited[key] === saved[key]) continue;
    if (isResettable(key) && edited[key].trim() === '') {
      if (overridden.includes(key)) body[key] = null;
      continue;
    }
    body[key] = key === 'projects.maxFileSizeMb' ? edited[key].trim() : edited[key];
  }
  return body;
}

@Component({
  selector: 'pl-settings',
  imports: [
    TranslocoPipe,
    I18nTextPipe,
    LogoUploadComponent,
    OcrSwitchComponent,
    OfficeFilesComponent,
    PalettePreviewComponent,
  ],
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
                class="pl-input"
                name="productName"
                maxlength="60"
                data-testid="productName"
                [value]="v['branding.productName']"
                (input)="set('branding.productName', $event)"
                (blur)="restoreName('branding.productName')"
              />
              <small class="hint">{{ 'admin.settings.nameHint' | transloco }}</small>
              @if (fieldError('branding.productName'); as e) {
                <small class="field-error">{{ e | plText }}</small>
              }
            </label>
            <pl-logo-upload
              [logoId]="logoId()"
              [disabled]="locked() || saving()"
              (changed)="logoChanged($event)"
              (paletteProposed)="applyProposal($event)"
            />
            <p class="hint" id="contrast-hint">{{ 'admin.settings.contrastHint' | transloco }}</p>
            @if (reports(); as reports) {
              @for (theme of themes; track theme) {
                @let report = reports[theme];
                <section class="theme" [attr.aria-labelledby]="'theme-' + theme">
                  <h2 [id]="'theme-' + theme">
                    {{ 'admin.settings.themes.' + theme | transloco }}
                  </h2>
                  <div class="theme-body">
                    <div class="colors">
                      @for (role of roles; track role) {
                        @let key = colorKey(theme, role);
                        @let fix = fixes()[key];
                        <div class="field color">
                          <label [for]="'color-' + theme + '-' + role">
                            {{ 'admin.settings.colors.' + colorLabel(theme, role) | transloco }}
                          </label>
                          <span class="color-row">
                            <input
                              type="color"
                              class="pl-color"
                              [id]="'color-' + theme + '-' + role"
                              [attr.data-testid]="key"
                              [attr.aria-describedby]="'checks-' + theme + '-' + role"
                              [attr.aria-invalid]="fix ? 'true' : null"
                              [value]="v[key]"
                              (input)="set(key, $event)"
                            />
                            <code>{{ v[key] }}</code>
                          </span>
                          <ul
                            class="checks"
                            [id]="'checks-' + theme + '-' + role"
                            [attr.data-testid]="'checks-' + key"
                          >
                            @for (check of checksOf(report, role); track check.id) {
                              <li [class.fail]="!check.pass" [attr.data-check]="check.id">
                                {{ 'admin.settings.checks.' + check.id | transloco }}:
                                {{
                                  'admin.settings.checkRatio'
                                    | transloco: { ratio: num(ratio(check)), min: num(check.min) }
                                }}
                                <strong>{{
                                  (check.pass
                                    ? 'admin.settings.checkPass'
                                    : 'admin.settings.checkFail'
                                  ) | transloco
                                }}</strong>
                              </li>
                            }
                          </ul>
                          @if (fix) {
                            <div class="fix">
                              <button
                                type="button"
                                class="pl-btn"
                                [attr.data-testid]="'fix-' + key"
                                (click)="applyFix(key, fix.hex)"
                              >
                                <span
                                  class="swatch"
                                  aria-hidden="true"
                                  [style.background-color]="fix.hex"
                                ></span>
                                {{ 'admin.settings.fix' | transloco: { hex: fix.hex } }}
                              </button>
                              <small class="hint" [attr.data-testid]="'fix-result-' + key">
                                {{
                                  'admin.settings.fixResult'
                                    | transloco
                                      : {
                                          check: ('admin.settings.checks.' + fix.check | transloco),
                                          before: num(fix.before),
                                          after: num(fix.after),
                                          hex: fix.hex,
                                        }
                                }}
                              </small>
                            </div>
                          }
                          @if (fieldError(key); as e) {
                            <small class="field-error">{{ e | plText }}</small>
                          }
                        </div>
                      }
                    </div>
                    <pl-palette-preview [report]="report" />
                  </div>
                </section>
              }
            }
            <label class="field">
              <span>{{ 'admin.settings.mascot' | transloco }}</span>
              <select
                class="pl-select"
                name="mascot"
                data-testid="mascot"
                aria-describedby="mascot-hint"
                (change)="set('branding.mascot', $event)"
              >
                @for (m of mascotOptions; track m) {
                  <option [value]="m" [selected]="v['branding.mascot'] === m">
                    {{ 'admin.settings.mascotOptions.' + m | transloco }}
                  </option>
                }
                @if (mascotOverridden()) {
                  <option value="" [selected]="v['branding.mascot'] === ''">
                    {{ 'admin.settings.mascotReset' | transloco }}
                  </option>
                }
              </select>
              <small class="hint" id="mascot-hint">
                {{ 'admin.settings.mascotHint' | transloco }}
              </small>
              @if (fieldError('branding.mascot'); as e) {
                <small class="field-error">{{ e | plText }}</small>
              }
            </label>
          </fieldset>

          <fieldset [disabled]="locked() || saving()">
            <legend>{{ 'admin.settings.assistant' | transloco }}</legend>
            <label class="field">
              <span>{{ 'admin.settings.assistantName' | transloco }}</span>
              <input
                type="text"
                class="pl-input"
                name="assistantName"
                maxlength="24"
                data-testid="assistantName"
                [value]="v['assistant.name']"
                (input)="set('assistant.name', $event)"
                (blur)="restoreName('assistant.name')"
              />
              <small class="hint">{{ 'admin.settings.nameHint' | transloco }}</small>
              @if (fieldError('assistant.name'); as e) {
                <small class="field-error">{{ e | plText }}</small>
              }
            </label>
            <label class="field">
              <span>{{ 'admin.settings.assistantGender' | transloco }}</span>
              <select
                class="pl-select"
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
              <select
                class="pl-select"
                name="language"
                data-testid="language"
                (change)="set('language', $event)"
              >
                @for (l of languages; track l) {
                  <option [value]="l" [selected]="v['language'] === l">
                    {{ 'admin.settings.languages.' + l | transloco }}
                  </option>
                }
              </select>
              <small class="hint">{{ 'admin.settings.languageHint' | transloco }}</small>
            </label>
          </fieldset>

          <fieldset [disabled]="locked() || saving()">
            <legend>{{ 'admin.settings.files' | transloco }}</legend>
            <label class="field">
              <span>{{ 'admin.settings.maxFileSizeMb' | transloco }}</span>
              <input
                type="number"
                class="pl-input"
                name="maxFileSizeMb"
                inputmode="numeric"
                min="1"
                [attr.max]="maxFileSizeCeiling"
                step="1"
                data-testid="maxFileSizeMb"
                aria-describedby="max-file-size-hint"
                [value]="v['projects.maxFileSizeMb']"
                (input)="set('projects.maxFileSizeMb', $event)"
                (blur)="restoreName('projects.maxFileSizeMb')"
              />
              <small class="hint" id="max-file-size-hint">
                {{ 'admin.settings.maxFileSizeHint' | transloco: { max: maxFileSizeCeiling } }}
              </small>
              @if (fieldError('projects.maxFileSizeMb'); as e) {
                <small class="field-error">{{ e | plText }}</small>
              }
            </label>
          </fieldset>

          @if (!locked()) {
            <div class="actions">
              <button
                type="submit"
                class="pl-btn pl-btn--primary"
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
        <pl-ocr-switch />
        <pl-office-files />
        <div class="sign-out">
          <button type="button" class="pl-btn" data-testid="settings-sign-out" (click)="signOut()">
            {{ 'admin.settings.signOut' | transloco }}
          </button>
          <small class="hint">{{
            'admin.settings.signOutHint' | transloco: { product: branding.name() }
          }}</small>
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
        min-width: 0;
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
      .field input[type='number'] {
        max-width: 120px;
      }
      .field > span,
      .field > label {
        font-weight: 500;
        font-size: 0.9rem;
      }
      .theme {
        margin-top: 16px;
      }
      h2 {
        font-size: 1rem;
        margin: 0 0 4px;
      }
      .theme-body {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
        gap: 12px 24px;
        align-items: start;
      }
      .color-row {
        display: inline-flex;
        align-items: center;
        gap: 8px;
      }
      .checks {
        margin: 4px 0 0;
        padding-left: 18px;
        font-size: 0.85rem;
        color: var(--pl-fg-muted);
      }
      .checks .fail {
        color: var(--pl-danger);
      }
      .fix {
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        gap: 4px;
        margin-top: 6px;
      }
      .swatch {
        width: 14px;
        height: 14px;
        border-radius: 3px;
        border: 1px solid var(--pl-border);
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
  protected readonly branding = inject(BrandingService);
  private readonly capabilities = inject(CapabilitiesService);
  private readonly router = inject(Router);
  private readonly language = inject(LanguageService);

  /** Single-user mode with the admin cookie: the sign-out applies. */
  protected readonly localAdmin = computed(() => this.capabilities.capabilities().admin === true);
  protected readonly signOutError = signal<I18nText | null>(null);

  protected readonly themes = PALETTE_THEMES;
  protected readonly roles = PALETTE_ROLES;
  protected readonly colorKey = colorKey;
  protected readonly colorLabel = colorLabel;
  protected readonly genders = ASSISTANT_GENDERS;
  protected readonly mascotOptions = ['true', 'false'] as const;
  protected readonly languages = APP_LANGUAGES;
  protected readonly maxFileSizeCeiling = PROJECT_MAX_FILE_SIZE_MB_CEILING;

  /** What the gateway last said. */
  private readonly stored = signal<Values | null>(null);
  /** The keys with a stored override, as the gateway last said. */
  private readonly overridden = signal<readonly AppSettingKey[]>([]);
  /** `branding.mascot` has a stored override, so there is something to reset. */
  protected readonly mascotOverridden = computed(() =>
    this.overridden().includes('branding.mascot'),
  );
  /** The form's current values; null until loaded. */
  protected readonly values = signal<Values | null>(null);
  protected readonly locked = signal(false);
  protected readonly saving = signal(false);
  /** The uploaded logo's asset id; null while the default logo applies. */
  protected readonly logoId = signal<string | null>(null);
  protected readonly loadError = signal<I18nText | null>(null);
  protected readonly saveError = signal<I18nText | null>(null);
  private readonly fieldErrors = signal<Readonly<Record<string, I18nText>>>({});
  /** True right after a successful save, until the next edit. */
  protected readonly savedNotice = signal(false);

  protected readonly dirty = computed(() => {
    const saved = this.stored();
    const values = this.values();
    return (
      saved !== null &&
      values !== null &&
      Object.keys(changedSettings(saved, values, this.overridden())).length > 0
    );
  });

  /** The contrast gate of both themes for the form's colours. */
  protected readonly reports = computed(() => {
    const values = this.values();
    return values ? paletteReports(values) : null;
  });

  /** The nearest passing tone per failing colour key. */
  protected readonly fixes = computed(() => {
    const reports = this.reports();
    const fixes: Partial<Record<ColorKey, ToneFix>> = {};
    if (!reports) return fixes;
    for (const theme of PALETTE_THEMES) {
      for (const role of PALETTE_ROLES) {
        const fix = toneFix(reports[theme], role);
        if (fix) fixes[colorKey(theme, role)] = fix;
      }
    }
    return fixes;
  });

  /** True while a theme whose colours changed fails the gate: Save refuses. */
  private readonly contrastBlocked = computed(() => {
    const saved = this.stored();
    const values = this.values();
    const reports = this.reports();
    if (!saved || !values || !reports) return false;
    return changedThemes(saved, values).some((theme) => !reports[theme].pass);
  });

  constructor() {
    void this.load();
  }

  protected checksOf(report: ThemeReport, role: PaletteRole): ContrastCheck[] {
    return report.checks.filter((c) => c.role === role);
  }

  protected ratio(check: ContrastCheck): string {
    return formatRatio(check.ratio);
  }

  /** A ratio as the active language writes it: 4.5 in English, 4,5 in Dutch. */
  protected num(value: number | string): string {
    const text = String(value);
    return this.language.lang() === 'nl' ? text.replace('.', ',') : text;
  }

  /** Replaces a failing colour with its nearest passing tone. */
  protected applyFix(key: ColorKey, hex: string): void {
    this.values.update((v) => (v ? { ...v, [key]: hex } : v));
    this.savedNotice.set(false);
    this.clearContrastError();
  }

  /** Fills the four colour fields with a palette proposal; Save applies it. */
  protected applyProposal(palette: PaletteColors): void {
    this.values.update((v) => {
      if (!v) return v;
      const next = { ...v };
      for (const theme of PALETTE_THEMES) {
        for (const role of PALETTE_ROLES) next[colorKey(theme, role)] = palette[theme][role];
      }
      return next;
    });
    this.savedNotice.set(false);
    this.clearContrastError();
  }

  /** A logo was uploaded or reset: show it at once, keep the form's unsaved edits. */
  protected logoChanged(res: AppSettingsResponse): void {
    this.logoId.set(res.logoId ?? null);
    this.locked.set(res.locked);
    this.branding.apply({ ...res.settings.branding, logoId: res.logoId });
  }

  /** Takes the gate's refusal down once the colours pass. */
  private clearContrastError(): void {
    if (this.saveError()?.key === CONTRAST_BLOCKED && !this.contrastBlocked()) {
      this.saveError.set(null);
    }
  }

  protected fieldError(key: AppSettingKey): I18nText | null {
    return this.fieldErrors()[key] ?? null;
  }

  protected set(key: AppSettingKey, event: Event): void {
    const value = (event.target as HTMLInputElement | HTMLSelectElement).value;
    this.values.update((v) => (v ? { ...v, [key]: value } : v));
    this.savedNotice.set(false);
    this.clearContrastError();
  }

  /**
   * A name or file size left blank without a stored override has nothing to reset: show the value
   * that applies again when the field loses focus. One with an override stays blank until Save
   * resets it.
   */
  protected restoreName(key: ResettableKey): void {
    const saved = this.stored();
    const values = this.values();
    if (!saved || !values || values[key].trim() !== '' || this.overridden().includes(key)) return;
    this.values.set({ ...values, [key]: saved[key] });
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
    const body = changedSettings(saved, values, this.overridden());
    if (Object.keys(body).length === 0) return;
    if (this.contrastBlocked()) {
      this.saveError.set(i18nText(CONTRAST_BLOCKED));
      return;
    }
    this.saving.set(true);
    this.saveError.set(null);
    this.fieldErrors.set({});
    try {
      const res = await this.api.update(body);
      this.show(res);
      this.branding.apply({ ...res.settings.branding, logoId: res.logoId });
      this.capabilities.reload();
      this.savedNotice.set(true);
    } catch (err) {
      if (err instanceof AppSettingsError) {
        this.saveError.set(err.text);
        this.fieldErrors.set(settingFieldErrors(err.fieldErrors));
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
    this.overridden.set(res.overridden);
    this.values.set(flat);
    this.locked.set(res.locked);
    this.logoId.set(res.logoId ?? null);
  }
}
