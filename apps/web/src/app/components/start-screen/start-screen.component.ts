/**
 * The start screen of a new, empty chat: a greeting, a line of help, and at
 * most three example questions about what the sources really contain.
 *
 * The greeting follows the browser's own clock and time zone (dayPart) and
 * names the user only when the identity provider sent a first name. It changes
 * while the page is open, so the chat page places this component outside the
 * live region of the message list: nobody wants "Good afternoon" read out at
 * noon.
 *
 * Example questions exist only for `scope` `all`, and only when the gateway
 * knows topics (SuggestionsService). Loading, a failure and "nothing known"
 * look the same: no questions, and a hint that promises nothing. An incognito
 * chat and a chosen project have their own hint, as those topics do not belong
 * there, and neither does the line about `@` and `/` (#480): not every source can
 * be picked there. A click emits the question; the page puts it in the composer and does
 * not send it.
 *
 * Topic labels and names are data from elsewhere: they go in with
 * translateLiteral() and are only ever shown as text.
 *
 * The button for the cow (CowComponent) is here because she cannot be reached
 * with a keyboard. `mascot` `off` means there is nothing to switch.
 */

import { Component, computed, inject, input, output } from '@angular/core';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';

import { LanguageService } from '../../i18n/language.service';
import { translateLiteral } from '../../i18n/translate-literal';
import { AuthService } from '../../services/auth.service';
import { ClockService } from '../../services/clock.service';
import { SuggestionsService } from '../../services/suggestions.service';
import { type ExampleQuestion, dayNumber, dayPart, exampleQuestions } from './start-screen.util';

/** Where the next question gets its answer from, or `blocked` when nothing can be asked. */
export type StartScope = 'all' | 'project' | 'incognito' | 'blocked';

/** The cow: on screen, hidden by this user, or not available at all (no button). */
export type MascotState = 'shown' | 'hidden' | 'off';

@Component({
  selector: 'pl-start-screen',
  imports: [TranslocoPipe],
  host: { '[class.room-for-cow]': "mascot() === 'shown'" },
  template: `
    <section class="start" data-testid="start-screen">
      <h2 class="greeting" data-testid="start-greeting">{{ greeting() }}</h2>
      @if (subtitleKey(); as key) {
        <p class="subtitle" data-testid="start-subtitle">{{ key | transloco }}</p>
      }
      @if (scope() === 'all') {
        <p class="commands" data-testid="start-commands">{{ 'chat.start.commands' | transloco }}</p>
      }
      @if (questions().length > 0) {
        <ul class="questions" [attr.aria-label]="'chat.start.examples' | transloco">
          @for (question of questions(); track question) {
            <li>
              <button
                type="button"
                class="question"
                data-testid="start-question"
                (click)="questionPick.emit(question)"
              >
                {{ question }}
              </button>
            </li>
          }
        </ul>
      }
      @if (mascot() !== 'off') {
        <button
          type="button"
          class="mascot-toggle"
          data-testid="mascot-toggle"
          (click)="mascotToggle.emit()"
        >
          {{
            (mascot() === 'shown' ? 'chat.start.mascot.hide' : 'chat.start.mascot.show') | transloco
          }}
        </button>
      }
    </section>
  `,
  styles: [
    `
      :host {
        display: block;
        flex: 1;
        min-width: 0;
        overflow-y: auto;
        padding: 24px 8px;
      }
      /* The cow stands on the box below and reaches this far up. The scrolling area ends above
         her, so she never covers a question, however far it is scrolled. */
      :host(.room-for-cow) {
        margin-bottom: 60px;
      }
      .start {
        max-width: 560px;
        margin: 8vh auto 0;
        text-align: center;
        overflow-wrap: anywhere;
      }
      .greeting {
        margin: 0 0 8px;
        font-size: clamp(1.6rem, 3.4vw, 2.1rem);
        font-weight: 600;
        line-height: 1.25;
        letter-spacing: -0.02em;
        text-wrap: balance;
        color: var(--pl-fg);
      }
      .subtitle {
        margin: 0;
        font-size: 0.95rem;
        line-height: 1.45;
        color: var(--pl-fg-muted);
      }
      .commands {
        margin: 4px 0 0;
        font-size: 0.85rem;
        line-height: 1.45;
        color: var(--pl-fg-muted);
      }
      .questions {
        margin: 22px 0 0;
        padding: 0;
        list-style: none;
        display: flex;
        flex-wrap: wrap;
        justify-content: center;
        gap: 10px;
      }
      .question {
        min-height: 44px;
        padding: 10px 16px;
        border: 1px solid var(--pl-border);
        border-radius: 22px;
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
        font: inherit;
        font-size: 0.9rem;
        line-height: 1.4;
        cursor: pointer;
        transition: background 120ms ease;
      }
      .question:hover,
      .question:focus-visible {
        background: var(--pl-hover);
      }
      .mascot-toggle {
        margin-top: 18px;
        min-height: 32px;
        padding: 4px 10px;
        border: 0;
        border-radius: 6px;
        background: transparent;
        color: var(--pl-fg-muted);
        font: inherit;
        font-size: 0.85rem;
        text-decoration: underline;
        text-underline-offset: 2px;
        cursor: pointer;
      }
      .mascot-toggle:hover {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      @media (pointer: coarse) {
        .mascot-toggle {
          min-height: 44px;
        }
      }
    `,
  ],
})
export class StartScreenComponent {
  readonly scope = input<StartScope>('all');
  /** The composer's "+" menu can add a file right now, so the hint may say so. */
  readonly canAddFile = input<boolean>(false);
  readonly mascot = input<MascotState>('off');
  /** An example question was picked, in the language it was shown in. */
  readonly questionPick = output<string>();
  /** "Hide the cow" or "Show the cow" was pressed. */
  readonly mascotToggle = output<void>();

  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);
  private readonly auth = inject(AuthService);
  private readonly suggestions = inject(SuggestionsService);
  private readonly now = inject(ClockService).minuteTick();

  private readonly part = computed(() => dayPart(new Date(this.now()).getHours()));
  /** Changes once a day, so the questions are not worked out again every minute. */
  private readonly today = computed(() => new Date(this.now()), {
    equal: (a, b) => dayNumber(a) === dayNumber(b),
  });

  protected readonly greeting = computed<string>(() => {
    this.language.lang();
    const key = `chat.start.greeting.${this.part()}`;
    const name = this.auth.user()?.givenName?.trim();
    return name
      ? translateLiteral(this.i18n, `${key}Named`, { name })
      : this.i18n.translate<string>(key);
  });

  protected readonly questions = computed<string[]>(() => {
    const lang = this.language.lang();
    return this.scope() === 'all'
      ? exampleQuestions(this.suggestions.topics(), this.today(), lang).map((q) => this.text(q))
      : [];
  });

  protected readonly subtitleKey = computed<string | null>(() => {
    switch (this.scope()) {
      case 'blocked':
        // The note above the composer says why.
        return null;
      case 'incognito':
        return 'chat.start.hint.incognito';
      case 'project':
        return 'chat.start.hint.project';
      case 'all':
        if (this.questions().length > 0) return 'chat.start.subtitle';
        return this.canAddFile() ? 'chat.start.hint.documentsOrFile' : 'chat.start.hint.documents';
    }
  });

  constructor() {
    // This component exists only while a chat is empty, so this is "an empty chat opens".
    this.suggestions.refreshIfStale();
  }

  private text(question: ExampleQuestion): string {
    const { key, topic, period } = question;
    return translateLiteral(this.i18n, key, {
      // The name of a space or project stands between quotation marks: it must not end them itself.
      topic: topic.replace(/["“”„]/g, ''),
      ...(period ? { period: this.i18n.translate<string>(`chat.start.period.${period}`) } : {}),
    });
  }
}
