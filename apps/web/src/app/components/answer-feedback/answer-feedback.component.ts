/**
 * Rating an answer (#299, ADR 0031): helpful or not, with an optional reason.
 *
 * A chunk of its own. MessageComponent shows it under a finished, stored answer while an
 * administrator has turned feedback on. While it is off (`offered` false), only a shared answer has
 * it, with one button: take the rating back.
 *
 *   - A rating is private. Sharing it is a second choice, made for this one answer: the user first
 *     reads exactly what an administrator gets to see (`feedback.preview`, from the gateway).
 *   - No preview means that the gateway does not let this answer be shared (a project, the chat's
 *     own files, an unknown origin). Then there is no button, only the reason.
 *   - Pressing the pressed thumb again removes the rating, also for the administrators.
 *
 * The rating itself lives on the message (ChatService.recordFeedback), so it is still there when
 * the user comes back from another page. A change shows once the gateway stored it. Buttons are
 * never disabled while that runs: a disabled button would drop the keyboard focus.
 *
 * The message list is a live region; this component is not (`aria-live="off"`), apart from its own
 * status line. Else every reason and button would be read out.
 */

import {
  Component,
  ElementRef,
  Injector,
  afterNextRender,
  computed,
  inject,
  input,
  signal,
  viewChild,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import {
  FEEDBACK_REASONS,
  type FeedbackRating,
  type FeedbackReason,
  type MessageFeedback,
  type MessageFeedbackRequest,
} from '@polder-ai/shared-types';

import type { I18nText } from '../../i18n/i18n-text';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import type { StoredAnswer } from '../../models/chat-message.model';
import { ChatService } from '../../services/chat.service';
import { FeedbackService, feedbackErrorText } from '../../services/feedback.service';

/** Per-instance ids: a chat holds many answers. */
let nextId = 0;

@Component({
  selector: 'pl-answer-feedback',
  imports: [TranslocoPipe, I18nTextPipe],
  host: { 'aria-live': 'off', '[attr.aria-busy]': 'busy()' },
  template: `
    @if (offered()) {
      <div class="row" role="group" [attr.aria-labelledby]="id + '-question'">
        <span class="question" [id]="id + '-question'">{{
          'chat.feedback.question' | transloco
        }}</span>
        @for (rating of ratings; track rating) {
          <button
            type="button"
            class="thumb"
            [attr.data-testid]="'feedback-' + rating"
            [attr.aria-pressed]="feedback()?.rating === rating"
            [attr.aria-label]="'chat.feedback.' + rating | transloco"
            [attr.title]="'chat.feedback.' + rating | transloco"
            (click)="rate(rating)"
          >
            <svg
              viewBox="0 0 24 24"
              width="18"
              height="18"
              aria-hidden="true"
              [class.down]="rating === 'down'"
            >
              <path
                d="M7 10v11H4a1 1 0 0 1-1-1v-9a1 1 0 0 1 1-1zm0 0 4-7a2.5 2.5 0 0 1 2.5 2.5V9H19a2 2 0 0 1 2 2.3l-1.3 8a2 2 0 0 1-2 1.7H7"
              />
            </svg>
          </button>
        }
      </div>

      @if (feedback()?.rating === 'down') {
        <div class="row" role="group" [attr.aria-labelledby]="id + '-reason'">
          <span class="question" [id]="id + '-reason'">{{ 'chat.feedback.why' | transloco }}</span>
          @for (reason of reasons; track reason) {
            <button
              type="button"
              class="reason"
              [attr.data-testid]="'feedback-reason-' + reason"
              [attr.aria-pressed]="feedback()?.reason === reason"
              (click)="because(reason)"
            >
              {{ 'chat.feedback.reason.' + reason | transloco }}
            </button>
          }
        </div>
      }
    }

    <p
      #status
      class="status"
      role="status"
      aria-live="polite"
      tabindex="-1"
      [id]="id + '-status'"
      data-testid="feedback-status"
    >
      @if (statusKey(); as key) {
        {{ key | transloco }}
      }
    </p>

    @if (!offered()) {
      @if (feedback()?.shared) {
        <button
          type="button"
          class="pl-btn pl-btn--sm share"
          data-testid="feedback-take-back"
          [attr.aria-describedby]="id + '-status'"
          (click)="takeBack()"
        >
          {{ 'chat.feedback.takeBack' | transloco }}
        </button>
      }
    } @else if (feedback()?.preview; as preview) {
      <button
        #shareButton
        type="button"
        class="pl-btn pl-btn--sm share"
        data-testid="feedback-share"
        [attr.aria-expanded]="feedback()?.shared ? null : panelOpen()"
        [attr.aria-controls]="panelOpen() ? id + '-panel' : null"
        (click)="feedback()?.shared ? stopSharing() : togglePanel()"
      >
        {{ (feedback()?.shared ? 'chat.feedback.stopSharing' : 'chat.feedback.share') | transloco }}
      </button>
      @if (panelOpen()) {
        <div
          #panel
          class="panel"
          role="group"
          tabindex="-1"
          data-testid="feedback-panel"
          [id]="id + '-panel'"
          [attr.aria-labelledby]="id + '-intro'"
          (keydown.escape)="closePanel()"
        >
          <p class="intro" [id]="id + '-intro'">{{ 'chat.feedback.panel.intro' | transloco }}</p>
          <dl>
            <dt>{{ 'chat.feedback.panel.question' | transloco }}</dt>
            <dd
              class="shared-question"
              data-testid="feedback-preview-question"
              [textContent]="preview.question"
            ></dd>
            <dt>{{ 'chat.feedback.panel.cited' | transloco }}</dt>
            @for (title of preview.citedTitles; track $index) {
              <dd data-testid="feedback-preview-title">{{ title }}</dd>
            } @empty {
              <dd>{{ 'chat.feedback.panel.citedNone' | transloco }}</dd>
            }
          </dl>
          <p>{{ 'chat.feedback.panel.hidden' | transloco }}</p>
          <div class="actions">
            <button
              type="button"
              class="pl-btn pl-btn--primary"
              data-testid="feedback-share-confirm"
              (click)="share()"
            >
              {{ 'chat.feedback.panel.confirm' | transloco }}
            </button>
            <button
              type="button"
              class="pl-btn"
              data-testid="feedback-share-cancel"
              (click)="closePanel()"
            >
              {{ 'common.actions.cancel' | transloco }}
            </button>
          </div>
        </div>
      }
    }

    @if (error(); as message) {
      <p class="error" role="alert" data-testid="feedback-error">{{ message | plText }}</p>
    }
  `,
  styles: [
    `
      :host {
        display: block;
        margin-top: 12px;
        color: var(--pl-fg-muted);
        font-size: 0.82rem;
        line-height: 1.5;
      }
      .row {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 6px;
      }
      .row + .row {
        margin-top: 6px;
      }
      .question {
        margin-right: 2px;
      }
      .thumb,
      .reason {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        box-sizing: border-box;
        min-height: 32px;
        border: 1px solid transparent;
        background: transparent;
        color: var(--pl-fg-muted);
        font: inherit;
        cursor: pointer;
      }
      .thumb {
        width: 32px;
        padding: 0;
        border-radius: 8px;
      }
      .reason {
        padding: 2px 12px;
        border-color: var(--pl-border);
        border-radius: 999px;
      }
      .thumb:hover,
      .reason:hover {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      .thumb[aria-pressed='true'],
      .reason[aria-pressed='true'] {
        border-color: var(--pl-accent);
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      svg {
        fill: none;
        stroke: currentColor;
        stroke-width: 1.8;
        stroke-linecap: round;
        stroke-linejoin: round;
      }
      /* Filled as well as bordered: the choice does not hang on a color. */
      .thumb[aria-pressed='true'] svg {
        fill: currentColor;
        fill-opacity: 0.35;
      }
      .down {
        transform: rotate(180deg);
      }
      .status {
        margin: 6px 0 0;
      }
      .status:empty {
        margin: 0;
      }
      .share {
        margin-top: 6px;
        min-height: 32px;
        color: var(--pl-fg);
      }
      .panel {
        margin-top: 8px;
        padding: 12px 14px;
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
      }
      .panel p {
        margin: 0;
      }
      .intro {
        font-weight: 600;
      }
      dl {
        margin: 10px 0;
      }
      dt {
        color: var(--pl-fg-muted);
      }
      dd {
        margin: 0 0 6px;
        overflow-wrap: anywhere;
      }
      /* A long question stays readable without pushing the buttons away. */
      .shared-question {
        max-height: 9em;
        overflow-y: auto;
        white-space: pre-wrap;
      }
      .actions {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        margin-top: 12px;
      }
      .error {
        margin: 6px 0 0;
        color: var(--pl-danger);
      }
      @media (pointer: coarse) {
        .thumb,
        .reason,
        .share,
        .actions .pl-btn {
          min-height: 44px;
        }
        .thumb {
          width: 44px;
        }
      }
    `,
  ],
})
export class AnswerFeedbackComponent {
  readonly answer = input.required<StoredAnswer>();
  /** The stored rating; null for none. */
  readonly feedback = input<MessageFeedback | null>(null);
  /** Answers can be rated now; false leaves only taking back what is shared. */
  readonly offered = input<boolean>(true);

  private readonly api = inject(FeedbackService);
  private readonly chat = inject(ChatService);
  private readonly injector = inject(Injector);
  private readonly shareButton = viewChild<ElementRef<HTMLElement>>('shareButton');
  private readonly status = viewChild<ElementRef<HTMLElement>>('status');
  private readonly panel = viewChild<ElementRef<HTMLElement>>('panel');

  protected readonly id = `pl-feedback-${nextId++}`;
  protected readonly ratings: readonly FeedbackRating[] = ['up', 'down'];
  protected readonly reasons = FEEDBACK_REASONS;

  protected readonly busy = signal(false);
  protected readonly error = signal<I18nText | null>(null);
  protected readonly panelOpen = signal(false);
  /** The rating was taken back just now; said once. */
  private readonly removed = signal(false);

  protected readonly statusKey = computed<string | null>(() => {
    const feedback = this.feedback();
    if (!feedback) return this.removed() ? 'chat.feedback.status.removed' : null;
    if (feedback.shared) return 'chat.feedback.status.shared';
    if (!this.offered()) return null;
    return feedback.preview ? 'chat.feedback.status.private' : 'chat.feedback.status.neverShared';
  });

  protected rate(rating: FeedbackRating): void {
    const current = this.feedback();
    if (current?.rating === rating) {
      void this.save(null);
    } else {
      void this.save({ rating, shared: current?.shared ?? false });
    }
  }

  /** The reason of a "not helpful"; pressing it again leaves the rating without one. */
  protected because(reason: FeedbackReason): void {
    const current = this.feedback();
    if (!current) return;
    void this.save({
      rating: 'down',
      ...(current.reason === reason ? {} : { reason }),
      shared: current.shared,
    });
  }

  protected togglePanel(): void {
    if (this.panelOpen()) {
      this.closePanel();
      return;
    }
    this.panelOpen.set(true);
    this.focusNext(this.panel);
  }

  protected closePanel(): void {
    this.panelOpen.set(false);
    this.focusNext(this.shareButton);
  }

  protected async share(): Promise<void> {
    if (await this.setShared(true)) this.closePanel();
  }

  protected async stopSharing(): Promise<void> {
    await this.setShared(false);
  }

  /** Removes the rating: the gateway changes none while ratings are off, so it goes as a whole. */
  protected async takeBack(): Promise<void> {
    // The button is gone then; its place in the page is not.
    if (await this.save(null)) this.focusNext(this.status);
  }

  private setShared(shared: boolean): Promise<boolean> {
    const current = this.feedback();
    if (!current) return Promise.resolve(false);
    const { rating, reason } = current;
    return this.save({ rating, ...(reason ? { reason } : {}), shared });
  }

  /** Stores `next`, or removes the rating (null); false when that did not work or one is running. */
  private async save(next: MessageFeedbackRequest | null): Promise<boolean> {
    if (this.busy()) return false;
    const answer = this.answer();
    this.busy.set(true);
    this.error.set(null);
    try {
      const stored = next
        ? await this.api.rate(answer, next)
        : (await this.api.unrate(answer), null);
      this.removed.set(stored === null);
      if (stored === null) this.panelOpen.set(false);
      this.chat.recordFeedback(answer.messageId, stored);
      return true;
    } catch (err) {
      this.error.set(feedbackErrorText(err));
      return false;
    } finally {
      this.busy.set(false);
    }
  }

  private focusNext(target: () => ElementRef<HTMLElement> | undefined): void {
    afterNextRender(() => target()?.nativeElement.focus(), { injector: this.injector });
  }
}
