/**
 * Language switch next to the theme toggle: a compact native select with
 * each language named in itself ("English", "Nederlands"). The choice is
 * stored (LanguageService) and `<html lang>` follows.
 *
 * Up to 800 px it drops its border and narrows, so it fits the compact
 * header (on a very narrow one the language name is cut with an ellipsis);
 * the select keeps its accessible name ("Language") either way.
 */

import { Component, inject } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';

import { type AppLang, LANGUAGE_NAMES, isAppLang } from '../i18n/i18n.config';
import { LanguageService } from '../i18n/language.service';

@Component({
  selector: 'pl-language-switch',
  imports: [TranslocoPipe],
  template: `
    <label class="switch" [attr.title]="'shell.language.label' | transloco">
      <svg
        class="icon"
        aria-hidden="true"
        viewBox="0 0 24 24"
        width="14"
        height="14"
        fill="none"
        stroke="currentColor"
        stroke-width="2"
        stroke-linecap="round"
        stroke-linejoin="round"
      >
        <circle cx="12" cy="12" r="9" />
        <path d="M3 12h18" />
        <path d="M12 3a14 14 0 0 1 0 18a14 14 0 0 1 0-18" />
      </svg>
      <span class="visually-hidden">{{ 'shell.language.label' | transloco }}</span>
      <select
        class="select"
        data-testid="language-switch"
        [attr.aria-label]="'shell.language.label' | transloco"
        [value]="language.lang()"
        (change)="onChange($event)"
      >
        @for (lang of language.available; track lang) {
          <option [value]="lang" [attr.lang]="lang" [selected]="lang === language.lang()">
            {{ names[lang] }}
          </option>
        }
      </select>
    </label>
  `,
  styles: [
    `
      :host {
        display: inline-flex;
      }
      .switch {
        position: relative;
        display: inline-flex;
        align-items: center;
        gap: 6px;
        border: 1px solid var(--pl-border);
        border-radius: 6px;
        padding: 0 4px 0 10px;
        color: var(--pl-fg);
        font-size: 0.85rem;
      }
      .switch:hover {
        background: var(--pl-hover);
      }
      /* The ring goes on the visible box, not on the borderless select. */
      .switch:focus-within {
        outline: 2px solid var(--pl-focus-ring);
        outline-offset: 2px;
      }
      .select {
        appearance: none;
        background: transparent;
        border: 0;
        color: inherit;
        font: inherit;
        padding: 6px 8px 6px 0;
        cursor: pointer;
      }
      .select:focus-visible {
        outline: none;
      }
      .select option {
        background: var(--pl-bg);
        color: var(--pl-fg);
      }
      .icon {
        flex-shrink: 0;
      }
      .visually-hidden {
        position: absolute;
        width: 1px;
        height: 1px;
        padding: 0;
        margin: -1px;
        overflow: hidden;
        clip: rect(0, 0, 0, 0);
        white-space: nowrap;
        border: 0;
      }
      /* Compact header: a 40 px target; the select still names its language. */
      @media (max-width: 800px) {
        /* On a narrow header the select gives way (name cut with an
           ellipsis) so the row does not wrap; 60 px keeps the select a
           24 px target. */
        :host {
          min-width: 60px;
        }
        .switch {
          flex: 1 1 auto;
          min-width: 0;
          height: 40px;
          border-color: transparent;
          color: var(--pl-fg-muted);
          padding: 0 2px 0 8px;
        }
        .switch:hover {
          color: var(--pl-fg);
        }
        .icon {
          width: 18px;
          height: 18px;
        }
        .select {
          flex: 1 1 auto;
          min-width: 0;
          max-width: 6.5em;
          text-overflow: ellipsis;
        }
      }
    `,
  ],
})
export class LanguageSwitchComponent {
  protected readonly language = inject(LanguageService);
  protected readonly names: Readonly<Record<AppLang, string>> = LANGUAGE_NAMES;

  protected onChange(event: Event): void {
    const value = (event.target as HTMLSelectElement).value;
    if (isAppLang(value)) {
      this.language.set(value);
    }
  }
}
