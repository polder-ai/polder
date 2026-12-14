/**
 * SetupLanguageComponent: the "Answer language" choice on the wizard's finish step (#431).
 *
 * The web app follows the browser, the answers follow the platform `language` (polder.yaml,
 * `en` as shipped, unless an admin saved another under Administration → Settings). Without
 * this choice a Dutch browser set up an installation that answers in English.
 *
 * It reads GET /api/settings and proposes a language (proposedAnswerLanguage in
 * setup.state.ts): a saved one stays, else the page language. `save()`, which the page calls
 * when the admin finishes setup, writes it with the same PUT /api/settings as Administration →
 * Settings (the gateway checks the value against the supported languages), and only when it
 * changes the language that applies. With `settings.locked` the choice is read-only.
 *
 * When the settings cannot be read, the step says so and setup goes on: the language can be
 * set later under Administration → Settings. A refused save stops the finish and says why.
 */

import { Component, computed, inject, signal } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import { APP_LANGUAGES, type AppLanguage, type AppSettingsResponse } from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { LanguageService } from '../../i18n/language.service';
import { AppSettingsError, AppSettingsService } from '../../services/app-settings.service';
import { answerLanguageUpdate, isAnswerLanguage, proposedAnswerLanguage } from './setup.state';

@Component({
  selector: 'pl-setup-language',
  imports: [TranslocoPipe, I18nTextPipe],
  template: `
    @if (settings(); as s) {
      <label class="field">
        <span>{{ 'setup.language.label' | transloco }}</span>
        <select
          class="pl-select"
          name="answerLanguage"
          data-testid="answer-language"
          [disabled]="s.locked || saving()"
          (change)="choose($event)"
        >
          @for (l of languages; track l) {
            <option [value]="l" [selected]="choice() === l">
              {{ 'admin.settings.languages.' + l | transloco }}
            </option>
          }
        </select>
        <small class="hint">
          {{ (s.locked ? 'setup.language.locked' : 'setup.language.hint') | transloco }}
        </small>
      </label>
    } @else if (loadFailed()) {
      <p class="hint" data-testid="answer-language-unknown">
        {{ 'setup.language.unknown' | transloco }}
      </p>
    }
    @if (saveError(); as err) {
      <div class="banner error" role="alert" data-testid="answer-language-failed">
        {{ 'setup.language.failed' | transloco }} {{ err | plText }}
      </div>
    }
  `,
  styles: [
    `
      .field {
        display: flex;
        flex-direction: column;
        gap: 4px;
        margin: 0 0 16px;
      }
      .field > span {
        font-weight: 500;
        font-size: 0.9rem;
      }
      .field select {
        max-width: 240px;
      }
      .hint {
        color: var(--pl-fg-muted);
      }
      .banner.error {
        padding: 10px 12px;
        border-radius: 6px;
        margin: 0 0 16px;
        border: 1px solid var(--pl-danger);
        color: var(--pl-danger);
      }
    `,
  ],
})
export class SetupLanguageComponent {
  private readonly api = inject(AppSettingsService);
  private readonly language = inject(LanguageService);

  protected readonly languages = APP_LANGUAGES;
  protected readonly settings = signal<AppSettingsResponse | null>(null);
  protected readonly loadFailed = signal(false);
  protected readonly saving = signal(false);
  protected readonly saveError = signal<I18nText | null>(null);
  /** The admin's own pick; until then the proposal follows the page language. */
  private readonly picked = signal<AppLanguage | null>(null);

  protected readonly choice = computed<AppLanguage | null>(() => {
    const settings = this.settings();
    if (!settings) return null;
    return this.picked() ?? proposedAnswerLanguage(settings, this.language.lang());
  });

  private readonly loaded: Promise<void>;

  constructor() {
    this.loaded = this.load();
  }

  protected choose(event: Event): void {
    const value = (event.target as HTMLSelectElement).value;
    if (isAnswerLanguage(value)) this.picked.set(value);
  }

  /**
   * Saves the chosen language when it changes the one that applies. True when setup may go on
   * (saved, nothing to save, or the settings could not be read); false when the save was
   * refused, with the reason on screen.
   */
  async save(): Promise<boolean> {
    await this.loaded;
    const settings = this.settings();
    const choice = this.choice();
    if (!settings || !choice) return true;
    const body = answerLanguageUpdate(settings, choice);
    if (!body) return true;
    this.saving.set(true);
    this.saveError.set(null);
    try {
      this.settings.set(await this.api.update(body));
      return true;
    } catch (err) {
      if (err instanceof AppSettingsError) {
        this.saveError.set(err.text);
        // Locked since the page read the settings: the choice becomes read-only, and the next
        // finish goes on with the language that applies.
        if (err.code === 'locked') {
          this.settings.set({ ...settings, locked: true });
          this.picked.set(null);
        }
      } else {
        this.saveError.set(i18nText('errors.unknown'));
      }
      return false;
    } finally {
      this.saving.set(false);
    }
  }

  private async load(): Promise<void> {
    try {
      this.settings.set(await this.api.get());
    } catch {
      this.loadFailed.set(true);
    }
  }
}
