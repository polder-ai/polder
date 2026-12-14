/**
 * Inline error renderer for the failure states the chat surface
 * distinguishes (ChatErrorState). Renders one of:
 *
 *   - `agent-skipped`      italic muted "Source X was skipped" (no action)
 *   - `all-agents-failed`  empty-result block + Try again
 *   - `fusion-unavailable` error block + Try again + a hint for administrators; when
 *                          the setup status (admin only, single-user mode) says the recorded
 *                          profile's models are missing (#422), the hint names them and links
 *                          to the setup page, which installs them
 *   - `fatal`              error block with the state's text + Try again
 *
 * Every text is a translation key under `errors.*` (the state's own `text`
 * for `fatal`, which comes from an API code or HTTP status). Texts that
 * name the portal get the product name as `{{ product }}`.
 *
 * Reserves `--pl-accent` for genuinely fatal copy; soft muted for the
 * agent-skip case so the visual weight matches the severity.
 */

import {
  Component,
  DestroyRef,
  computed,
  effect,
  inject,
  input,
  output,
  signal,
  untracked,
} from '@angular/core';
import { RouterLink } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';
import { AGENT_SOURCES, type RetrievalSource } from '@polder-ai/shared-types';

import { type I18nText, i18nText } from '../i18n/i18n-text';
import { I18nTextPipe } from '../i18n/i18n-text.pipe';
import { SetupApiService } from '../pages/setup/setup-api.service';
import { sourceNameKey } from '../services/access.util';
import { BrandingService } from '../services/branding.service';
import type { ChatErrorState } from '../services/chat.service';

@Component({
  selector: 'pl-error-inline',
  imports: [TranslocoPipe, I18nTextPipe, RouterLink],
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
            @if (missingModels(); as missing) {
              @if (missing.length > 0) {
                {{
                  'errors.chat.fusionUnavailable.modelMissing'
                    | transloco: { models: missing.join(', '), product: branding.name() }
                }}
              } @else {
                {{
                  'errors.chat.fusionUnavailable.modelMissingUnnamed'
                    | transloco: { product: branding.name() }
                }}
              }
              <a routerLink="/setup" data-testid="error-inline-fusion-setup">{{
                'errors.chat.fusionUnavailable.setupLink' | transloco
              }}</a>
            } @else {
              {{ 'errors.chat.fusionUnavailable.body' | transloco: { product: branding.name() } }}
            }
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
  private readonly setupApi = inject(SetupApiService);
  private readonly abort = new AbortController();

  readonly state = input.required<ChatErrorState>();
  readonly retry = output<void>();

  /**
   * The recorded profile's models that are not on disk while Polder runs (#422), as the setup
   * status names them (possibly none by name); null when the status does not say so.
   */
  protected readonly missingModels = signal<string[] | null>(null);

  constructor() {
    inject(DestroyRef).onDestroy(() => this.abort.abort());
    effect(() => {
      if (this.state().kind === 'fusion-unavailable') untracked(() => void this.checkModels());
    });
  }

  /**
   * Asks the setup status once per answer model failure. It answers the administrator of a
   * single-user install only: anybody else (403), sign-in mode (404) and a failure keep the
   * general hint.
   */
  private async checkModels(): Promise<void> {
    try {
      const status = await this.setupApi.status(this.abort.signal);
      const missing =
        status.channel.mode === 'running' &&
        status.state === 'models-missing' &&
        status.profile.recorded;
      this.missingModels.set(missing ? (status.models.missing ?? []) : null);
    } catch {
      this.missingModels.set(null);
    }
  }

  /** "Source X was skipped", with the source's display name when it is a known agent. */
  readonly agentSkipText = computed<I18nText>(() => {
    const src = this.state().source ?? '';
    const known =
      src === 'project' ||
      src === 'conversation' ||
      src === 'incognito' ||
      (AGENT_SOURCES as readonly string[]).includes(src);
    return i18nText('errors.chat.agentSkipped', {
      source: known ? i18nText(sourceNameKey(src as RetrievalSource)) : src,
    });
  });
}
