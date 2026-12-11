/**
 * Scroll container that renders the active chat history.
 *
 * Auto-scrolls to the bottom whenever the message count changes (new
 * user/assistant message arrives) or a request starts or finishes (so the
 * loading indicator stays in view). Not on every streamed token: the reader
 * keeps their place while an answer is being written.
 *
 * The onboarding title names the assistant once its name is known
 * (ASSISTANT_NAME).
 */

import {
  Component,
  ElementRef,
  afterRenderEffect,
  computed,
  inject,
  input,
  output,
  viewChild,
} from '@angular/core';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';

import type { StreamPhase } from '@polder-ai/shared-types';

import type { ChatMessage } from '../models/chat-message.model';
import { ASSISTANT_NAME } from '../services/assistant.util';
import { ErrorInlineComponent } from './error-inline.component';
import type { SnippetImageRef } from './image-lightbox.component';
import { LoadingIndicatorComponent } from './loading-indicator.component';
import { MessageComponent, type CitationRef } from './message.component';
import { ThinkingIndicatorComponent } from './thinking-indicator.component';
import type { ChatErrorState } from '../services/chat.service';

/**
 * Onboarding example prompts, as translation keys (plain text, no DOM
 * markup). Clicking a chip lifts the translated question into the composer
 * (no auto-submit).
 */
export const ONBOARDING_PROMPTS: readonly string[] = [
  'chat.onboarding.prompts.onboarding',
  'chat.onboarding.prompts.issues',
  'chat.onboarding.prompts.backup',
  'chat.onboarding.prompts.release',
];

@Component({
  selector: 'pl-message-list',
  imports: [
    MessageComponent,
    LoadingIndicatorComponent,
    ThinkingIndicatorComponent,
    ErrorInlineComponent,
    TranslocoPipe,
  ],
  template: `
    <div #scroller class="scroller" role="log" aria-live="polite">
      @if (messages().length === 0 && !loading()) {
        <section class="empty" data-testid="onboarding">
          <h2 class="empty-title">
            @if (assistantName(); as assistant) {
              {{ 'chat.onboarding.titleNamed' | transloco: { assistant } }}
            } @else {
              {{ 'chat.onboarding.title' | transloco }}
            }
          </h2>
          <p class="empty-sub">{{ 'chat.onboarding.subtitle' | transloco }}</p>
          <ul class="prompt-chips" [attr.aria-label]="'chat.onboarding.examples' | transloco">
            @for (chip of prompts; track chip) {
              <li>
                <button type="button" class="prompt-chip" (click)="pickPrompt(chip)">
                  {{ chip | transloco }}
                </button>
              </li>
            }
          </ul>
        </section>
      } @else {
        @for (msg of messages(); track msg.id) {
          <pl-message
            [message]="msg"
            (citationClick)="citationClick.emit({ messageId: msg.id, ref: $event })"
            (retry)="retry.emit()"
            (imageClick)="imageClick.emit($event)"
          />
        }
        @if (errorState(); as err) {
          <pl-error-inline [state]="err" (retry)="retry.emit()" />
        }
        @if (streaming()) {
          <pl-thinking-indicator [phase]="phase()" [active]="streaming()" [waiting]="waiting()" />
        } @else if (loading()) {
          <pl-loading-indicator />
        }
      }
    </div>
  `,
  styles: [
    `
      .scroller {
        flex: 1;
        overflow-y: auto;
        padding: 24px 8px;
        scroll-behavior: smooth;
      }
      .empty {
        max-width: 560px;
        margin: 12vh auto 0;
        text-align: center;
        color: var(--pl-fg-muted);
      }
      .empty-title {
        margin: 0 0 8px;
        font-size: 1.4rem;
        font-weight: 500;
        color: var(--pl-fg);
      }
      .empty-sub {
        margin: 0;
        font-size: 0.95rem;
      }
      .prompt-chips {
        margin: 24px 0 0;
        padding: 0;
        list-style: none;
        display: flex;
        flex-direction: column;
        gap: 10px;
        align-items: stretch;
      }
      .prompt-chip {
        width: 100%;
        text-align: left;
        background: var(--pl-bg-muted);
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 10px 14px;
        border-radius: 999px;
        cursor: pointer;
        font: inherit;
        font-size: 0.9rem;
        line-height: 1.4;
        transition: background 120ms ease;
      }
      .prompt-chip:hover,
      .prompt-chip:focus-visible {
        background: var(--pl-hover);
      }
    `,
  ],
})
export class MessageListComponent {
  readonly messages = input.required<ChatMessage[]>();
  readonly loading = input<boolean>(false);
  readonly streaming = input<boolean>(false);
  readonly phase = input<StreamPhase | null>(null);
  /** The question waits for the chat's files (#413): "Reading the file…". */
  readonly waiting = input<boolean>(false);
  readonly errorState = input<ChatErrorState | null>(null);
  readonly citationClick = output<{ messageId: string; ref: CitationRef }>();
  readonly retry = output<void>();
  /** Bubbles up a thumbnail click (message strip or nested sources-list) so
   * the chat page can drive the single shared image lightbox. */
  readonly imageClick = output<SnippetImageRef>();
  readonly promptPick = output<string>();
  /** Onboarding prompt chips — exposed as a static class field for testability. */
  readonly prompts = ONBOARDING_PROMPTS;

  protected readonly assistantName = inject(ASSISTANT_NAME);
  private readonly i18n = inject(TranslocoService);
  private readonly scroller = viewChild<ElementRef<HTMLDivElement>>('scroller');
  /** Changes with the number of messages only, not with every streamed token. */
  private readonly messageCount = computed(() => this.messages().length);

  constructor() {
    afterRenderEffect((onCleanup) => {
      this.messageCount();
      this.loading();
      const el = this.scroller()?.nativeElement;
      if (!el) {
        return;
      }
      // Scroll in the next frame, not right after this render: the scroll
      // height has to include every answer's HTML (e.g. a loaded thread of
      // long answers), and MessageComponent writes a streaming answer's text
      // once per animation frame.
      const frame = requestAnimationFrame(() => {
        el.scrollTop = el.scrollHeight;
      });
      onCleanup(() => cancelAnimationFrame(frame));
    });
  }

  /** Emits the chip's text in the active language. */
  protected pickPrompt(key: string): void {
    this.promptPick.emit(this.i18n.translate(key));
  }

  // Test seam — used by ElementRef-free environments to assert the contract.
  /* istanbul ignore next */
  protected readonly host = inject(ElementRef);
}
