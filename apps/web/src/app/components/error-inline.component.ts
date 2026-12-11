/**
 * Inline error renderer for the failure states the chat surface
 * distinguishes (ChatErrorState). Renders one of:
 *
 *   - `agent-skipped`      italic muted "Source X was skipped" (no action)
 *   - `all-agents-failed`  empty-result block + Try again
 *   - `fusion-unavailable` error block + Try again + a hint for administrators
 *   - `fatal`              error block with the state's text + Try again
 *
 * Every text is a translation key under `errors.*` (the state's own `text`
 * for `fatal`, which comes from an API code or HTTP status). Texts that
 * name the portal get the product name as `{{ product }}`.
 *
 * Reserves `--pl-accent` for genuinely fatal copy; soft muted for the
 * agent-skip case so the visual weight matches the severity.
 */

import { Component, computed, inject, input, output } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import { AGENT_SOURCES, type RetrievalSource } from '@polder-ai/shared-types';

import { type I18nText, i18nText } from '../i18n/i18n-text';
import { I18nTextPipe } from '../i18n/i18n-text.pipe';
import { sourceNameKey } from '../services/access.util';
import { BrandingService } from '../services/branding.service';
import type { ChatErrorState } from '../services/chat.service';

@Component({
  selector: 'pl-error-inline',
  imports: [TranslocoPipe, I18nTextPipe],
  template: `
    @switch (state().kind) {
      @case ('agent-skipped') {
        <p class="agent-skip" role="status" data-testid="error-inline-agent-skipped">
          {{ agentSkipText() | plText }}
        </p>
      }
      @case ('all-agents-failed') {
        <div class="block muted" role="alert" data-testid="error-inline-all-failed">
          <p class="title">{{ 'errors.chat.allFailed.title' | transloco }}</p>
          <p class="body">{{ 'errors.chat.allFailed.body' | transloco }}</p>
          <button type="button" class="action" (click)="retry.emit()">
            {{ 'common.actions.retry' | transloco }}
          </button>
        </div>
      }
      @case ('fusion-unavailable') {
        <div class="block fatal" role="alert" data-testid="error-inline-fusion">
          <p class="title">{{ 'errors.stream.fusion_unavailable' | transloco }}</p>
          <p class="body" data-testid="error-inline-fusion-hint">
            {{ 'errors.chat.fusionUnavailable.body' | transloco: { product: branding.name() } }}
          </p>
          <button type="button" class="action" (click)="retry.emit()">
            {{ 'common.actions.retry' | transloco }}
          </button>
        </div>
      }
      @case ('fatal') {
        <div class="block fatal" role="alert" data-testid="error-inline-fatal">
          <p class="title">{{ state().text | plText }}</p>
          <p class="body">{{ 'errors.chat.fatal.body' | transloco }}</p>
          <button type="button" class="action" (click)="retry.emit()">
            {{ 'common.actions.retry' | transloco }}
          </button>
        </div>
      }
    }
  `,
  styles: [
    `
      :host {
        display: block;
        margin: 6px 0 14px;
      }
      .agent-skip {
        margin: 6px 0;
        color: var(--pl-fg-muted);
        font-style: italic;
        font-size: 0.85rem;
      }
      .block {
        border: 1px solid var(--pl-border);
        background: var(--pl-bg-muted);
        border-radius: 10px;
        padding: 14px 16px;
        max-width: 560px;
      }
      .block.fatal {
        border-left: 3px solid var(--pl-accent);
      }
      .title {
        margin: 0 0 4px;
        font-weight: 600;
        font-size: 0.95rem;
        color: var(--pl-fg);
      }
      .body {
        margin: 0 0 10px;
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
        line-height: 1.5;
      }
      .actions {
        display: flex;
        gap: 12px;
        align-items: center;
      }
      .action {
        background: transparent;
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 6px 12px;
        border-radius: 6px;
        cursor: pointer;
        font: inherit;
        font-size: 0.85rem;
      }
      .action:hover,
      .action:focus-visible {
        background: var(--pl-hover);
      }
      .hint {
        font-size: 0.8rem;
        color: var(--pl-fg-muted);
      }
    `,
  ],
})
export class ErrorInlineComponent {
  protected readonly branding = inject(BrandingService);

  readonly state = input.required<ChatErrorState>();
  readonly retry = output<void>();

  /** "Source X was skipped", with the source's display name when it is a known agent. */
  readonly agentSkipText = computed<I18nText>(() => {
    const src = this.state().source ?? '';
    const known =
      src === 'project' ||
      src === 'conversation' ||
      (AGENT_SOURCES as readonly string[]).includes(src);
    return i18nText('errors.chat.agentSkipped', {
      source: known ? i18nText(sourceNameKey(src as RetrievalSource)) : src,
    });
  });
}
