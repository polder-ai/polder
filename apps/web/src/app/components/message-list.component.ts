/**
 * Scroll container that renders the active chat history.
 *
 * Auto-scrolls to the bottom whenever the message count changes (new
 * user/assistant message arrives) or a request starts or finishes (so the
 * loading indicator stays in view). Not on every streamed token: the reader
 * keeps their place while an answer is being written.
 *
 * An empty chat shows what the parent projects: the start screen, placed before
 * the log. The log itself is a live region, so the start screen must not be in
 * it (its greeting changes with the clock), but it is always in the DOM: a
 * screen reader only follows a live region that was there before its content.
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

import type { StreamPhase } from '@polder-ai/shared-types';

import type { ChatMessage } from '../models/chat-message.model';
import { ErrorInlineComponent } from './error-inline.component';
import type { SnippetImageRef } from './image-lightbox.component';
import { LoadingIndicatorComponent } from './loading-indicator.component';
import { MessageComponent, type CitationRef } from './message.component';
import { ThinkingIndicatorComponent } from './thinking-indicator.component';
import type { ChatErrorState } from '../services/chat.service';

@Component({
  selector: 'pl-message-list',
  imports: [
    MessageComponent,
    LoadingIndicatorComponent,
    ThinkingIndicatorComponent,
    ErrorInlineComponent,
  ],
  template: `
    <ng-content />
    <div #scroller class="scroller" [class.scroller-empty]="empty()" role="log" aria-live="polite">
      @if (!empty()) {
        @for (msg of messages(); track msg.id) {
          <pl-message
            [message]="msg"
            [feedback]="feedback()"
            (citationClick)="citationClick.emit({ messageId: msg.id, ref: $event })"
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
      /* No room of its own while the chat is empty, but still there for screen readers. */
      .scroller-empty {
        flex: 0 0 0;
        padding: 0;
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
  /** The user may rate answers (#299). */
  readonly feedback = input<boolean>(false);
  readonly citationClick = output<{ messageId: string; ref: CitationRef }>();
  readonly retry = output<void>();
  /** Bubbles up a thumbnail click (message strip or nested sources-list) so
   * the chat page can drive the single shared image lightbox. */
  readonly imageClick = output<SnippetImageRef>();

  /** A new chat without a message: only what the parent projects shows. */
  protected readonly empty = computed(() => this.messages().length === 0 && !this.loading());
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

  // Test seam — used by ElementRef-free environments to assert the contract.
  /* istanbul ignore next */
  protected readonly host = inject(ElementRef);
}
