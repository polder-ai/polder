/**
 * LogoUploadComponent: choose, preview and upload the product logo (ADR 0012). Standalone, so
 * the Settings page and a later setup wizard can both embed it.
 *
 *   - The admin picks a PNG. The browser checks and draws it (logo.util.ts: the PNG signature,
 *     the size caps, a canvas per variant) and shows the logo, the favicon and the maskable app
 *     icon as `data:` previews, with a palette proposal for both themes that passes the
 *     contrast gate.
 *   - "Use this logo" sends the set (POST /api/settings/logo, multipart, one field per
 *     LogoVariant) and emits `changed` with the settings answer, so the host applies the new
 *     `logoId` at once. "Back to the default logo" sends DELETE.
 *   - "Use the proposed colors" emits `paletteProposed`; the host fills its color fields and
 *     the admin saves as usual. Nothing is saved by the proposal itself.
 *
 * The gateway checks every file again; its 400 `invalid_logo` lists the reason per variant
 * (English, from the API), 409 `locked` and the HTTP errors show their usual texts.
 */

import { Component, InjectionToken, computed, inject, input, output, signal } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { AppSettingsResponse } from '@polder-ai/shared-types';

import { environment } from '../../../environments/environment';
import { injectApiFetch } from '../../http/api-transport';
import { httpErrorText } from '../../i18n/error-texts';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { PALETTE_THEMES, type PaletteColors } from '../../services/palette.util';
import {
  LOGO_INPUT_MAX_BYTES,
  LOGO_INPUT_MAX_SIDE,
  LogoFileProblem,
  type ProcessedLogo,
  processLogo,
} from './logo.util';

/** Turns the chosen file into the upload set (processLogo; a stand-in in specs). */
export const LOGO_PROCESSOR = new InjectionToken<(file: Blob) => Promise<ProcessedLogo>>(
  'LOGO_PROCESSOR',
  { providedIn: 'root', factory: () => processLogo },
);

/** The logo route of the settings API. */
export const LOGO_API_URL = `${environment.apiBaseUrl}/api/settings/logo`;

@Component({
  selector: 'pl-logo-upload',
  imports: [TranslocoPipe, I18nTextPipe],
  template: `
    <section class="logo" aria-labelledby="logo-title">
      <h2 id="logo-title">{{ 'admin.settings.logo.title' | transloco }}</h2>
      <p class="hint">{{ 'admin.settings.logo.hint' | transloco }}</p>
      <p class="current" data-testid="logo-current">
        {{ (logoId() ? 'admin.settings.logo.current' : 'admin.settings.logo.default') | transloco }}
      </p>

      <div class="row">
        <label class="pl-btn pl-file__button">
          <span>{{ 'admin.settings.logo.choose' | transloco }}</span>
          <input
            type="file"
            class="pl-file__input"
            accept="image/png"
            data-testid="logo-file"
            [disabled]="busy() || disabled()"
            (change)="choose($event)"
          />
        </label>
        @if (logoId() && !disabled()) {
          <button
            type="button"
            class="pl-btn"
            data-testid="logo-reset"
            [disabled]="busy()"
            (click)="reset()"
          >
            {{ 'admin.settings.logo.reset' | transloco }}
          </button>
        }
      </div>

      <p class="status" role="status" aria-live="polite">
        @if (processing()) {
          {{ 'admin.settings.logo.processing' | transloco }}
        } @else if (notice(); as n) {
          {{ n | transloco }}
        }
      </p>

      @if (error(); as err) {
        <div class="error" role="alert" data-testid="logo-error">
          {{ err | plText }}
          @if (fieldErrors().length > 0) {
            <ul>
              @for (e of fieldErrors(); track e[0]) {
                <li>
                  <code>{{ e[0] }}</code>: {{ e[1] }}
                </li>
              }
            </ul>
          }
        </div>
      }

      @if (ready(); as logo) {
        <div
          class="previews"
          role="group"
          data-testid="logo-previews"
          [attr.aria-label]="'admin.settings.logo.previewLabel' | transloco"
        >
          <figure>
            <img class="preview-logo" [src]="logo.previews.logo" alt="" />
            <figcaption>{{ 'admin.settings.logo.previewLogo' | transloco }}</figcaption>
          </figure>
          <figure>
            <img [src]="logo.previews.favicon" alt="" width="32" height="32" />
            <figcaption>{{ 'admin.settings.logo.previewFavicon' | transloco }}</figcaption>
          </figure>
          <figure>
            <img class="maskable" [src]="logo.previews.maskable" alt="" width="72" height="72" />
            <figcaption>{{ 'admin.settings.logo.previewMaskable' | transloco }}</figcaption>
          </figure>
        </div>
        <button
          type="button"
          class="pl-btn pl-btn--primary"
          data-testid="logo-upload"
          [disabled]="busy() || disabled()"
          (click)="upload()"
        >
          {{ 'admin.settings.logo.upload' | transloco }}
        </button>

        <div class="proposal" data-testid="logo-proposal">
          <h3>{{ 'admin.settings.logo.proposal' | transloco }}</h3>
          <p class="hint">{{ 'admin.settings.logo.proposalHint' | transloco }}</p>
          <ul>
            @for (theme of themes; track theme) {
              @let c = logo.proposal[theme];
              <li [attr.data-testid]="'logo-proposal-' + theme">
                <span class="swatch" aria-hidden="true" [style.background-color]="c.accent"></span>
                <span
                  class="swatch"
                  aria-hidden="true"
                  [style.background-color]="c.secondary"
                ></span>
                {{
                  'admin.settings.logo.proposalTheme'
                    | transloco
                      : {
                          theme: ('admin.settings.themes.' + theme | transloco),
                          accent: c.accent,
                          secondary: c.secondary,
                        }
                }}
              </li>
            }
          </ul>
          <button
            type="button"
            class="pl-btn"
            data-testid="logo-use-proposal"
            [disabled]="disabled()"
            (click)="useProposal()"
          >
            {{ 'admin.settings.logo.useProposal' | transloco }}
          </button>
        </div>
      }
    </section>
  `,
  styles: [
    `
      h2 {
        font-size: 1rem;
        margin: 16px 0 4px;
      }
      h3 {
        font-size: 0.95rem;
        margin: 12px 0 4px;
      }
      .hint,
      .current {
        color: var(--pl-fg-muted);
        margin: 4px 0;
      }
      .row {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 8px 16px;
      }
      .previews {
        display: flex;
        flex-wrap: wrap;
        align-items: flex-end;
        gap: 16px;
        margin: 8px 0;
      }
      figure {
        margin: 0;
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 4px;
        font-size: 0.85rem;
        color: var(--pl-fg-muted);
      }
      .preview-logo {
        max-width: 152px;
        max-height: 48px;
      }
      .maskable {
        border-radius: 50%;
      }
      .proposal ul {
        list-style: none;
        margin: 4px 0 8px;
        padding: 0;
      }
      .proposal li {
        display: flex;
        align-items: center;
        gap: 6px;
        margin: 2px 0;
      }
      .swatch {
        width: 14px;
        height: 14px;
        border-radius: 3px;
        border: 1px solid var(--pl-border);
      }
      .error {
        border: 1px solid var(--pl-danger);
        color: var(--pl-danger);
        border-radius: 6px;
        padding: 8px 12px;
        margin: 8px 0;
      }
      .error ul {
        margin: 4px 0 0;
        padding-left: 18px;
      }
    `,
  ],
})
export class LogoUploadComponent {
  private readonly apiFetch = injectApiFetch();
  private readonly process = inject(LOGO_PROCESSOR);

  /** The current logo's asset id; null while the default logo applies. */
  readonly logoId = input<string | null>(null);
  /** Read-only (settings locked, or the host is saving). */
  readonly disabled = input(false);
  /** The settings answer after an upload or a reset. */
  readonly changed = output<AppSettingsResponse>();
  /** The proposal, when the admin takes it. */
  readonly paletteProposed = output<PaletteColors>();

  protected readonly themes = PALETTE_THEMES;
  protected readonly processing = signal(false);
  protected readonly sending = signal(false);
  protected readonly busy = computed(() => this.processing() || this.sending());
  /** The processed logo waiting to be uploaded. */
  protected readonly ready = signal<ProcessedLogo | null>(null);
  protected readonly error = signal<I18nText | null>(null);
  /** [variant, reason] of a 400 `invalid_logo`. */
  protected readonly fieldErrors = signal<[string, string][]>([]);
  /** The last success, as a translation key. */
  protected readonly notice = signal<string | null>(null);

  protected async choose(event: Event): Promise<void> {
    const input = event.target as HTMLInputElement;
    const file = input.files?.[0];
    // The same file may be chosen again after a refusal.
    input.value = '';
    if (!file) return;
    this.clearMessages();
    this.ready.set(null);
    this.processing.set(true);
    try {
      this.ready.set(await this.process(file));
    } catch (err) {
      this.error.set(fileProblemText(err));
    } finally {
      this.processing.set(false);
    }
  }

  protected async upload(): Promise<void> {
    const logo = this.ready();
    if (!logo || this.busy()) return;
    const form = new FormData();
    for (const [variant, blob] of logo.files) form.append(variant, blob, `${variant}.png`);
    const res = await this.send('POST', form);
    if (res) {
      this.ready.set(null);
      this.notice.set('admin.settings.logo.uploaded');
      this.changed.emit(res);
    }
  }

  protected async reset(): Promise<void> {
    if (this.busy()) return;
    const res = await this.send('DELETE');
    if (res) {
      this.notice.set('admin.settings.logo.resetDone');
      this.changed.emit(res);
    }
  }

  protected useProposal(): void {
    const logo = this.ready();
    if (logo) this.paletteProposed.emit(structuredClone(logo.proposal));
  }

  private clearMessages(): void {
    this.error.set(null);
    this.fieldErrors.set([]);
    this.notice.set(null);
  }

  /** One request to the logo route; the answer, or null with the error shown. */
  private async send(
    method: 'POST' | 'DELETE',
    body?: FormData,
  ): Promise<AppSettingsResponse | null> {
    this.clearMessages();
    this.sending.set(true);
    try {
      let res: Response;
      try {
        // No Content-Type: the browser sets the multipart boundary itself.
        res = await this.apiFetch(LOGO_API_URL, {
          method,
          headers: { Accept: 'application/json' },
          body,
        });
      } catch {
        this.error.set(i18nText('errors.network'));
        return null;
      }
      let parsed: unknown = null;
      try {
        parsed = await res.json();
      } catch {
        // Not JSON: the status decides.
      }
      if (res.ok) return parsed as AppSettingsResponse;
      this.showError(res.status, parsed);
      return null;
    } finally {
      this.sending.set(false);
    }
  }

  private showError(status: number, parsed: unknown): void {
    const body =
      parsed !== null && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
    if (body['code'] === 'invalid_logo') {
      this.error.set(i18nText('admin.settings.logo.errors.invalid'));
      const fields = body['fieldErrors'];
      if (fields !== null && typeof fields === 'object') {
        this.fieldErrors.set(
          Object.entries(fields as Record<string, unknown>).filter(
            (e): e is [string, string] => typeof e[1] === 'string',
          ),
        );
      }
    } else if (body['code'] === 'locked') {
      this.error.set(i18nText('errors.settings.locked'));
    } else {
      this.error.set(httpErrorText(status, parsed));
    }
  }
}

/** The text of a refused file. */
function fileProblemText(err: unknown): I18nText {
  if (!(err instanceof LogoFileProblem)) return i18nText('admin.settings.logo.errors.unreadable');
  switch (err.code) {
    case 'tooLarge':
      return i18nText('admin.settings.logo.errors.tooLarge', {
        maxMb: LOGO_INPUT_MAX_BYTES / (1024 * 1024),
      });
    case 'tooManyPixels':
      return i18nText('admin.settings.logo.errors.tooManyPixels', { max: LOGO_INPUT_MAX_SIDE });
    default:
      return i18nText(`admin.settings.logo.errors.${err.code}`);
  }
}
