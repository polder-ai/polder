/**
 * SetupBrandingComponent: the wizard's optional branding step (issue #48), a compact form of
 * Administration → Settings (ADR 0011, 0012): the product name, the assistant's name, the logo
 * (the standalone LogoUploadComponent, which uploads on its own button), the four brand
 * colors through the same contrast gate as the settings page (palette.util.ts, with the
 * nearest passing tone in one click and a live preview per theme), and the largest file a
 * user may upload (`projects.maxFileSizeMb`, #307), shown with the value that applies.
 *
 * "Save and continue" sends only what changed (PUT /api/settings, a partial update) and
 * applies the new branding at once; it refuses, and says why, while a theme whose colors
 * changed fails the gate. "Skip" changes nothing. Both end the step (`done`). With
 * `settings.locked` in polder.yaml the form is read-only and the step only continues.
 */

import { Component, computed, inject, output, signal } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import {
  type AppSettingKey,
  type AppSettingsResponse,
  PROJECT_MAX_FILE_SIZE_MB_CEILING,
} from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import {
  AppSettingsError,
  AppSettingsService,
  settingFieldErrors,
} from '../../services/app-settings.service';
import { BrandingService } from '../../services/branding.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import {
  PALETTE_ROLES,
  PALETTE_THEMES,
  type PaletteColors,
  type PaletteRole,
  type PaletteTheme,
  colorSettingKey,
} from '../../services/palette.util';
import { LogoUploadComponent } from '../admin/logo-upload.component';
import { PalettePreviewComponent } from '../admin/palette-preview.component';
import {
  type ResettableKey,
  type ToneFix,
  changedSettings,
  changedThemes,
  flatSettings,
  paletteReports,
  toneFix,
} from '../admin/settings.component';

type Values = Record<AppSettingKey, string>;

@Component({
  selector: 'pl-setup-branding',
  imports: [TranslocoPipe, I18nTextPipe, LogoUploadComponent, PalettePreviewComponent],
  template: `
    @if (loadError(); as err) {
      <div class="banner error" role="alert" data-testid="branding-load-error">
        {{ err | plText }}
      </div>
      <div class="actions">
        <button type="button" class="pl-btn" data-testid="branding-skip" (click)="done.emit()">
          {{ 'setup.branding.skip' | transloco }}
        </button>
      </div>
    }

    @if (values(); as v) {
      @if (locked()) {
        <p class="banner" data-testid="branding-locked">
          {{ 'admin.settings.locked' | transloco }}
        </p>
      }
      <form (submit)="$event.preventDefault(); save()" novalidate>
        <fieldset [disabled]="locked() || saving()">
          <legend>{{ 'setup.branding.names' | transloco }}</legend>
          <label class="field">
            <span>{{ 'admin.settings.productName' | transloco }}</span>
            <input
              type="text"
              class="pl-input"
              name="productName"
              maxlength="60"
              data-testid="branding-productName"
              [value]="v['branding.productName']"
              (input)="set('branding.productName', $event)"
              (blur)="restoreName('branding.productName')"
            />
            <small class="hint">{{ 'admin.settings.nameHint' | transloco }}</small>
            @if (fieldError('branding.productName'); as e) {
              <small class="field-error">{{ e | plText }}</small>
            }
          </label>
          <label class="field">
            <span>{{ 'admin.settings.assistantName' | transloco }}</span>
            <input
              type="text"
              class="pl-input"
              name="assistantName"
              maxlength="24"
              data-testid="branding-assistantName"
              [value]="v['assistant.name']"
              (input)="set('assistant.name', $event)"
              (blur)="restoreName('assistant.name')"
            />
            <small class="hint">{{ 'admin.settings.nameHint' | transloco }}</small>
            @if (fieldError('assistant.name'); as e) {
              <small class="field-error">{{ e | plText }}</small>
            }
          </label>
        </fieldset>

        <fieldset [disabled]="locked() || saving()">
          <legend>{{ 'setup.branding.look' | transloco }}</legend>
          <pl-logo-upload
            [logoId]="logoId()"
            [disabled]="locked() || saving()"
            (changed)="logoChanged($event)"
            (paletteProposed)="applyProposal($event)"
          />
          <p class="hint">{{ 'admin.settings.contrastHint' | transloco }}</p>
          @if (reports(); as reports) {
            @for (theme of themes; track theme) {
              @let report = reports[theme];
              <div class="theme">
                <div class="colors">
                  @for (role of roles; track role) {
                    @let key = colorKey(theme, role);
                    @let fix = fixes()[key];
                    <div class="field color">
                      <label [for]="'setup-color-' + theme + '-' + role">
                        {{ 'admin.settings.colors.' + colorLabel(theme, role) | transloco }}
                      </label>
                      <span class="color-row">
                        <input
                          type="color"
                          class="pl-color"
                          [id]="'setup-color-' + theme + '-' + role"
                          [attr.data-testid]="'branding-' + key"
                          [attr.aria-invalid]="fix ? 'true' : null"
                          [value]="v[key]"
                          (input)="set(key, $event)"
                        />
                        <code>{{ v[key] }}</code>
                        <span class="verdict" [class.fail]="!!fix">
                          {{
                            (fix ? 'admin.settings.checkFail' : 'admin.settings.checkPass')
                              | transloco
                          }}
                        </span>
                      </span>
                      @if (fix) {
                        <button
                          type="button"
                          class="pl-btn fix"
                          [attr.data-testid]="'branding-fix-' + key"
                          (click)="applyFix(key, fix.hex)"
                        >
                          {{ 'admin.settings.fix' | transloco: { hex: fix.hex } }}
                        </button>
                      }
                    </div>
                  }
                </div>
                <pl-palette-preview [report]="report" />
              </div>
            }
          }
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
              data-testid="branding-maxFileSizeMb"
              aria-describedby="setup-max-file-size-hint"
              [value]="v['projects.maxFileSizeMb']"
              (input)="set('projects.maxFileSizeMb', $event)"
              (blur)="restoreName('projects.maxFileSizeMb')"
            />
            <small class="hint" id="setup-max-file-size-hint">
              {{ 'admin.settings.maxFileSizeHint' | transloco: { max: maxFileSizeCeiling } }}
            </small>
            @if (fieldError('projects.maxFileSizeMb'); as e) {
              <small class="field-error">{{ e | plText }}</small>
            }
          </label>
        </fieldset>

        @if (saveError(); as err) {
          <div class="banner error" role="alert" data-testid="branding-save-error">
            {{ err | plText }}
          </div>
        }
        <div class="actions">
          <button
            type="submit"
            class="pl-btn pl-btn--primary"
            data-testid="branding-save"
            [disabled]="saving()"
          >
            {{ (dirty() ? 'setup.branding.save' : 'setup.next') | transloco }}
          </button>
          <button
            type="button"
            class="pl-btn"
            data-testid="branding-skip"
            [disabled]="saving()"
            (click)="done.emit()"
          >
            {{ 'setup.branding.skip' | transloco }}
          </button>
        </div>
      </form>
    }
  `,
  styles: [
    `
      fieldset {
        border: 1px solid var(--pl-border);
        border-radius: var(--pl-radius);
        padding: 8px 16px 16px;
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
      .field > span,
      .field > label {
        font-weight: 500;
        font-size: 0.9rem;
      }
      .field input[type='text'] {
        max-width: 360px;
      }
      .field input[type='number'] {
        max-width: 120px;
      }
      .theme {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
        gap: 12px 24px;
        align-items: start;
        margin-top: 12px;
      }
      .color-row {
        display: inline-flex;
        align-items: center;
        gap: 8px;
      }
      .verdict {
        color: var(--pl-fg-muted);
        font-size: 0.85rem;
      }
      .verdict.fail,
      .field-error {
        color: var(--pl-danger);
      }
      .fix {
        align-self: flex-start;
      }
      .hint {
        color: var(--pl-fg-muted);
      }
      .actions {
        display: flex;
        gap: 12px;
      }
      .banner {
        padding: 10px 12px;
        border-radius: 6px;
        margin: 0 0 16px;
        background: var(--pl-accent-special-bg);
        border: 1px solid var(--pl-accent-special-border);
      }
      .banner.error {
        background: none;
        border-color: var(--pl-danger);
        color: var(--pl-danger);
      }
    `,
  ],
})
export class SetupBrandingComponent {
  private readonly api = inject(AppSettingsService);
  private readonly branding = inject(BrandingService);
  private readonly capabilities = inject(CapabilitiesService);

  /** The step is over: saved, skipped, or nothing to save. */
  readonly done = output<void>();

  protected readonly themes = PALETTE_THEMES;
  protected readonly roles = PALETTE_ROLES;
  protected readonly maxFileSizeCeiling = PROJECT_MAX_FILE_SIZE_MB_CEILING;

  private readonly stored = signal<Values | null>(null);
  private readonly overridden = signal<readonly AppSettingKey[]>([]);
  protected readonly values = signal<Values | null>(null);
  protected readonly locked = signal(false);
  protected readonly saving = signal(false);
  protected readonly logoId = signal<string | null>(null);
  protected readonly loadError = signal<I18nText | null>(null);
  protected readonly saveError = signal<I18nText | null>(null);
  private readonly fieldErrors = signal<Readonly<Record<string, I18nText>>>({});

  protected readonly dirty = computed(() => {
    const saved = this.stored();
    const values = this.values();
    return (
      saved !== null &&
      values !== null &&
      Object.keys(changedSettings(saved, values, this.overridden())).length > 0
    );
  });

  protected readonly reports = computed(() => {
    const values = this.values();
    return values ? paletteReports(values) : null;
  });

  protected readonly fixes = computed(() => {
    const reports = this.reports();
    const fixes: Partial<Record<string, ToneFix>> = {};
    if (!reports) return fixes;
    for (const theme of PALETTE_THEMES) {
      for (const role of PALETTE_ROLES) {
        const fix = toneFix(reports[theme], role);
        if (fix) fixes[this.colorKey(theme, role)] = fix;
      }
    }
    return fixes;
  });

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

  protected colorKey(theme: PaletteTheme, role: PaletteRole): AppSettingKey {
    return colorSettingKey(theme, role) as AppSettingKey;
  }

  protected colorLabel(theme: PaletteTheme, role: PaletteRole): string {
    return `${theme}${role === 'accent' ? 'Accent' : 'Secondary'}`;
  }

  protected fieldError(key: AppSettingKey): I18nText | null {
    return this.fieldErrors()[key] ?? null;
  }

  protected set(key: AppSettingKey, event: Event): void {
    const value = (event.target as HTMLInputElement).value;
    this.values.update((v) => (v ? { ...v, [key]: value } : v));
  }

  /** A field left blank without a stored override shows the value that applies again on blur. */
  protected restoreName(key: ResettableKey): void {
    const saved = this.stored();
    const values = this.values();
    if (!saved || !values || values[key].trim() !== '' || this.overridden().includes(key)) return;
    this.values.set({ ...values, [key]: saved[key] });
  }

  protected applyFix(key: AppSettingKey, hex: string): void {
    this.values.update((v) => (v ? { ...v, [key]: hex } : v));
  }

  protected applyProposal(palette: PaletteColors): void {
    this.values.update((v) => {
      if (!v) return v;
      const next = { ...v };
      for (const theme of PALETTE_THEMES) {
        for (const role of PALETTE_ROLES) next[this.colorKey(theme, role)] = palette[theme][role];
      }
      return next;
    });
  }

  protected logoChanged(res: AppSettingsResponse): void {
    this.logoId.set(res.logoId ?? null);
    this.locked.set(res.locked);
    this.branding.apply({ ...res.settings.branding, logoId: res.logoId });
  }

  private async load(): Promise<void> {
    try {
      this.show(await this.api.get());
    } catch (err) {
      this.loadError.set(err instanceof AppSettingsError ? err.text : i18nText('errors.unknown'));
    }
  }

  protected async save(): Promise<void> {
    const saved = this.stored();
    const values = this.values();
    if (!saved || !values || this.locked() || !this.dirty()) {
      this.done.emit();
      return;
    }
    if (this.contrastBlocked()) {
      this.saveError.set(i18nText('admin.settings.contrastBlocked'));
      return;
    }
    this.saving.set(true);
    this.saveError.set(null);
    this.fieldErrors.set({});
    try {
      const res = await this.api.update(changedSettings(saved, values, this.overridden()));
      this.show(res);
      this.branding.apply({ ...res.settings.branding, logoId: res.logoId });
      this.capabilities.reload();
      this.done.emit();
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

  private show(res: AppSettingsResponse): void {
    const flat = flatSettings(res.settings);
    this.stored.set(flat);
    this.overridden.set(res.overridden);
    this.values.set(flat);
    this.locked.set(res.locked);
    this.logoId.set(res.logoId ?? null);
  }
}
