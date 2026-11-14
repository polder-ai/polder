/**
 * PalettePreviewComponent: a small live sample of one theme's palette on the
 * Settings page (ADR 0012), painted from a ThemeReport of palette.util.ts
 * rather than from the page's own tokens, so both themes show side by side
 * while the admin edits: body and muted text on the derived page background,
 * the accent as link text on the page, a panel and a highlighted row, the
 * secondary color as text, an accent-filled button with its text color, and a
 * button with the focus ring drawn. Nothing in it is interactive.
 */

import { Component, computed, input } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';

import type { ThemeReport } from '../../services/palette.util';

@Component({
  selector: 'pl-palette-preview',
  imports: [TranslocoPipe],
  template: `
    @let r = report();
    @let n = r.neutrals;
    <div
      class="preview"
      role="group"
      [attr.aria-label]="
        'admin.settings.preview.label'
          | transloco: { theme: ('admin.settings.themes.' + r.theme | transloco) }
      "
      [attr.data-testid]="'preview-' + r.theme"
      [style.background-color]="n.bg"
      [style.color]="n.fg"
      [style.border-color]="n.border"
    >
      <p>
        {{ 'admin.settings.preview.text' | transloco }}
        <span [style.color]="n.fgMuted">{{ 'admin.settings.preview.muted' | transloco }}</span>
      </p>
      <p class="link" data-testid="preview-accent" [style.color]="r.colors.accent">
        {{ 'admin.settings.preview.link' | transloco }}
      </p>
      <p data-testid="preview-secondary" [style.color]="r.colors.secondary">
        {{ 'admin.settings.preview.secondary' | transloco }}
      </p>
      @for (surface of surfaces(); track $index) {
        <p class="surface link" [style.background-color]="surface" [style.color]="r.colors.accent">
          {{ 'admin.settings.preview.link' | transloco }}
        </p>
      }
      <p class="buttons">
        <span
          class="sample-button"
          data-testid="preview-button"
          [style.background-color]="r.colors.accent"
          [style.color]="r.onAccent"
          >{{ 'admin.settings.preview.button' | transloco }}</span
        >
        <span
          class="sample-button focused"
          data-testid="preview-focus"
          [style.background-color]="n.bgMuted"
          [style.color]="n.fg"
          [style.border-color]="n.border"
          [style.outline-color]="r.colors.accent"
          >{{ 'admin.settings.preview.focus' | transloco }}</span
        >
      </p>
    </div>
  `,
  styles: [
    `
      .preview {
        border: 1px solid;
        border-radius: 8px;
        padding: 10px 12px;
        font-size: 0.9rem;
      }
      p {
        margin: 0 0 6px;
      }
      .link {
        text-decoration: underline;
      }
      .surface {
        padding: 2px 6px;
        border-radius: 4px;
      }
      .buttons {
        display: flex;
        flex-wrap: wrap;
        gap: 12px;
        margin: 10px 0 4px;
      }
      .sample-button {
        display: inline-block;
        padding: 4px 12px;
        border: 1px solid transparent;
        border-radius: 6px;
      }
      /* As global.css draws the focus ring: 2px, 2px away from the control. */
      .focused {
        outline: 2px solid;
        outline-offset: 2px;
      }
    `,
  ],
})
export class PalettePreviewComponent {
  readonly report = input.required<ThemeReport>();

  /** The muted panel and the highlighted row, where the accent also sits as text. */
  protected readonly surfaces = computed(() => {
    const n = this.report().neutrals;
    return [n.bgMuted, n.hover];
  });
}
