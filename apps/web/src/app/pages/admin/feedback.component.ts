/**
 * FeedbackPageComponent: Administration → Answer feedback (#299, ADR 0031).
 *
 *   - The switch of `feedback.enabled`, off by default. With settings.locked in polder.yaml the
 *     page only says what the configuration chose. The ratings stay when it is turned off.
 *   - The ratings that users shared: the question, the titles the answer cited, the rating and the
 *     day. The gateway leaves out who shared it and what the answer said, so there is nothing of
 *     that here.
 *   - The export: the chosen ratings with what a good answer cites, as a question set that
 *     tools/eval_citations.py reads. A "helpful" rating proposes the titles its answer cited; for a
 *     "not helpful" one only the administrator knows them, so they start empty.
 *
 * Questions and titles come from users and their documents: they are only ever shown as text.
 */

import {
  Component,
  DOCUMENT,
  ElementRef,
  Injector,
  afterNextRender,
  computed,
  inject,
  linkedSignal,
  resource,
  signal,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { AppSettingsResponse, FeedbackItem } from '@polder-ai/shared-types';

import { ConfirmDialogComponent } from '../../components/confirm-dialog.component';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { LanguageService } from '../../i18n/language.service';
import { AppSettingsError, AppSettingsService } from '../../services/app-settings.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import { FeedbackError, FeedbackService, feedbackErrorText } from '../../services/feedback.service';
import { onGatewayReconnect } from '../../services/gateway-reconnect.util';
import { downloadJson } from './access-admin.util';
import { lastLoaded, reloadFailed } from './admin.util';

/** The gateway's limits of one question in the export. */
const MAX_TITLES = 20;
const MAX_TITLE_LENGTH = 500;

/** What the administrator says about one rating, for the export. */
interface Draft {
  chosen: boolean;
  /** A good answer says that nothing was found. */
  abstain: boolean;
  /** One title or path per line. */
  expected: string;
}

type Drafts = Readonly<Record<string, Draft>>;

function newDraft(item: FeedbackItem): Draft {
  return {
    chosen: false,
    abstain: false,
    expected: item.rating === 'up' ? item.citedTitles.join('\n') : '',
  };
}

function titlesOf(draft: Draft): string[] {
  return [
    ...new Set(
      draft.expected
        .split('\n')
        .map((line) => line.trim())
        .filter((line) => line !== ''),
    ),
  ];
}

/** What is missing before `draft` can be a question, or null. */
function draftProblem(draft: Draft): I18nText | null {
  if (draft.abstain) return null;
  const titles = titlesOf(draft);
  if (titles.length === 0) return i18nText('admin.feedback.expectedMissing');
  return titles.length > MAX_TITLES || titles.some((title) => title.length > MAX_TITLE_LENGTH)
    ? i18nText('admin.feedback.expectedTooLong', { items: MAX_TITLES, length: MAX_TITLE_LENGTH })
    : null;
}

@Component({
  selector: 'pl-feedback-page',
  imports: [ConfirmDialogComponent, I18nTextPipe, TranslocoPipe],
  template: `
    <div class="page">
      <h1>{{ 'admin.feedback.title' | transloco }}</h1>

      <section class="card" aria-labelledby="feedback-switch-title">
        <h2 id="feedback-switch-title">{{ 'admin.feedback.switch.title' | transloco }}</h2>
        <p class="hint">{{ 'admin.feedback.switch.intro' | transloco }}</p>
        @if (settings(); as current) {
          <p class="state" role="status" aria-live="polite" data-testid="feedback-state">
            {{ (enabled() ? 'admin.feedback.switch.on' : 'admin.feedback.switch.off') | transloco }}
          </p>
          @if (current.locked) {
            <p class="hint" data-testid="feedback-locked">
              {{ 'admin.settings.locked' | transloco }}
            </p>
          } @else {
            <button
              type="button"
              class="pl-btn"
              data-testid="feedback-toggle"
              [attr.aria-disabled]="switching()"
              (click)="toggle()"
            >
              {{
                (enabled() ? 'admin.feedback.switch.turnOff' : 'admin.feedback.switch.turnOn')
                  | transloco
              }}
            </button>
          }
        } @else if (!settingsError()) {
          <p class="hint">{{ 'admin.common.loading' | transloco }}</p>
        }
        @if (switchError() ?? settingsError(); as message) {
          <p class="error" role="alert" data-testid="feedback-switch-error">
            {{ message | plText }}
          </p>
        }
      </section>

      @if (enabled()) {
        <section aria-labelledby="feedback-list-title">
          <h2 id="feedback-list-title" tabindex="-1">
            {{ 'admin.feedback.list.title' | transloco }}
          </h2>
          @if (listError(); as message) {
            <p class="error" role="alert" data-testid="feedback-list-error">
              {{ message | plText }}
            </p>
          }
          @if (items().length === 0) {
            @if (list.isLoading()) {
              <p class="hint">{{ 'admin.common.loading' | transloco }}</p>
            } @else if (!listError()) {
              <p class="hint" data-testid="feedback-empty">
                {{ 'admin.feedback.list.empty' | transloco }}
              </p>
            }
          } @else {
            <p class="hint">{{ 'admin.feedback.list.intro' | transloco }}</p>
            <div class="bar">
              <label class="check">
                <input
                  type="checkbox"
                  data-testid="feedback-all"
                  [checked]="allChosen()"
                  [indeterminate]="chosen().length > 0 && !allChosen()"
                  (change)="chooseAll($event)"
                />
                {{ 'admin.feedback.list.all' | transloco }}
              </label>
              <button
                type="button"
                class="pl-btn pl-btn--primary"
                data-testid="feedback-export"
                [attr.aria-disabled]="exporting() || chosen().length === 0"
                (click)="export()"
              >
                {{ 'admin.feedback.export.button' | transloco: { count: chosen().length } }}
              </button>
            </div>
            <p role="status" aria-live="polite" class="status" data-testid="feedback-exported">
              @if (exported(); as text) {
                {{ text | plText }}
              }
            </p>
            @if (actionError(); as message) {
              <p class="error" role="alert" data-testid="feedback-action-error">
                {{ message | plText }}
              </p>
            }
            <ul class="items">
              @for (item of items(); track item.id) {
                @let draft = drafts()[item.id]!;
                @let problem = checked() && draft.chosen ? problemOf(draft) : null;
                <li class="card" data-testid="feedback-item">
                  <div class="item-head">
                    <label class="check question">
                      <input
                        type="checkbox"
                        [checked]="draft.chosen"
                        (change)="patch(item.id, { chosen: isChecked($event) })"
                      />
                      <span>{{ item.question }}</span>
                    </label>
                    <button
                      type="button"
                      class="pl-btn pl-btn--sm"
                      data-testid="feedback-remove"
                      [attr.aria-label]="
                        'admin.feedback.remove.label' | transloco: { question: item.question }
                      "
                      (click)="removing.set(item)"
                    >
                      {{ 'admin.feedback.remove.button' | transloco }}
                    </button>
                  </div>
                  <div class="item-body">
                    <p class="meta">
                      <strong>{{ 'chat.feedback.' + item.rating | transloco }}</strong>
                      @if (item.reason) {
                        · {{ 'chat.feedback.reason.' + item.reason | transloco }}
                      }
                      · <time [attr.datetime]="item.createdAt.slice(0, 10)">{{ day(item) }}</time>
                    </p>
                    <p class="cited">
                      {{
                        (item.citedTitles.length > 0
                          ? 'admin.feedback.list.cited'
                          : 'admin.feedback.list.citedNone'
                        ) | transloco
                      }}
                    </p>
                    @if (item.citedTitles.length > 0) {
                      <ul class="titles">
                        @for (title of item.citedTitles; track $index) {
                          <li>{{ title }}</li>
                        }
                      </ul>
                    }
                    @if (draft.chosen) {
                      <div class="expect">
                        <label [attr.for]="'expect-' + item.id">{{
                          'admin.feedback.expect.label' | transloco
                        }}</label>
                        <select
                          class="pl-select"
                          [id]="'expect-' + item.id"
                          (change)="patch(item.id, { abstain: valueOf($event) === 'abstain' })"
                        >
                          <option value="answer" [selected]="!draft.abstain">
                            {{ 'admin.feedback.expect.answer' | transloco }}
                          </option>
                          <option value="abstain" [selected]="draft.abstain">
                            {{ 'admin.feedback.expect.abstain' | transloco }}
                          </option>
                        </select>
                        @if (!draft.abstain) {
                          <label [attr.for]="'expected-' + item.id">{{
                            'admin.feedback.expected.label' | transloco
                          }}</label>
                          <textarea
                            class="pl-input"
                            rows="3"
                            data-testid="feedback-expected"
                            [id]="'expected-' + item.id"
                            [value]="draft.expected"
                            [attr.aria-describedby]="
                              'expected-hint-' +
                              item.id +
                              (problem ? ' expected-error-' + item.id : '')
                            "
                            [attr.aria-invalid]="problem ? true : null"
                            (input)="patch(item.id, { expected: valueOf($event) })"
                          ></textarea>
                          <p class="hint" [id]="'expected-hint-' + item.id">
                            {{ 'admin.feedback.expected.hint' | transloco }}
                          </p>
                        }
                        @if (problem) {
                          <p
                            class="error"
                            data-testid="feedback-expected-error"
                            [id]="'expected-error-' + item.id"
                          >
                            {{ problem | plText }}
                          </p>
                        }
                      </div>
                    }
                  </div>
                </li>
              }
            </ul>
          }
        </section>
      }
    </div>
    <pl-confirm-dialog
      [open]="removing() !== null"
      [title]="'admin.feedback.remove.title' | transloco"
      [message]="'admin.feedback.remove.message' | transloco"
      [confirmLabel]="'admin.feedback.remove.button' | transloco"
      [danger]="true"
      (confirm)="remove()"
      (cancel)="removing.set(null)"
    />
  `,
  styles: [
    `
      .page {
        max-width: 760px;
      }
      h1 {
        font-size: 1.1rem;
        margin: 0 0 14px;
      }
      h2 {
        font-size: 1rem;
        margin: 0 0 8px;
      }
      p {
        margin: 8px 0;
        line-height: 1.5;
      }
      .card {
        margin: 0 0 16px;
        padding: 12px 16px 16px;
        border: 1px solid var(--pl-border);
        border-radius: 8px;
      }
      .hint,
      .meta,
      .cited {
        color: var(--pl-fg-muted);
        font-size: 0.86rem;
      }
      .meta strong {
        color: var(--pl-fg);
        font-weight: 600;
      }
      .state,
      .status {
        font-size: 0.92rem;
        font-weight: 500;
      }
      .error {
        color: var(--pl-danger);
        font-size: 0.86rem;
      }
      .bar {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 8px 16px;
        margin: 12px 0;
        padding: 0 17px;
      }
      .check {
        display: flex;
        align-items: flex-start;
        gap: 10px;
        min-width: 0;
        cursor: pointer;
      }
      .check input {
        flex: none;
        width: 18px;
        height: 18px;
        margin: 2px 0 0;
      }
      .items {
        margin: 0;
        padding: 0;
        list-style: none;
      }
      .items .card {
        margin-bottom: 10px;
        padding-bottom: 12px;
      }
      .item-head {
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 12px;
      }
      .item-head .pl-btn {
        flex: none;
      }
      .question {
        font-weight: 500;
        overflow-wrap: anywhere;
        white-space: pre-wrap;
      }
      /* Under the question, past its checkbox. */
      .item-body {
        padding-left: 28px;
      }
      .item-body p {
        margin: 4px 0;
      }
      .titles {
        margin: 0;
        padding-left: 18px;
        font-size: 0.86rem;
        overflow-wrap: anywhere;
      }
      .expect {
        margin-top: 12px;
      }
      .expect label {
        display: block;
        margin: 8px 0 4px;
        font-size: 0.86rem;
        font-weight: 500;
      }
      @media (max-width: 800px) {
        .item-body {
          padding-left: 0;
        }
      }
      @media (pointer: coarse) {
        .pl-btn {
          min-height: 44px;
        }
      }
    `,
  ],
})
export class FeedbackPageComponent {
  private readonly api = inject(FeedbackService);
  private readonly settingsApi = inject(AppSettingsService);
  private readonly capabilities = inject(CapabilitiesService);
  private readonly language = inject(LanguageService);
  private readonly doc = inject(DOCUMENT);
  private readonly host = inject<ElementRef<HTMLElement>>(ElementRef);
  private readonly injector = inject(Injector);

  // ------------------------------------------------------------------ the switch

  private readonly settingsRes = resource({ loader: () => this.settingsApi.get() });
  private readonly loadedSettings = lastLoaded<AppSettingsResponse | null>(this.settingsRes, null);
  /** What the gateway last said, also in its answer to a change. */
  protected readonly settings = linkedSignal(() => this.loadedSettings());
  protected readonly enabled = computed(() => this.settings()?.settings.feedback.enabled === true);
  protected readonly settingsError = computed(() =>
    this.settingsRes.status() === 'error' ? settingsErrorText(this.settingsRes.error()) : null,
  );
  protected readonly switching = signal(false);
  protected readonly switchError = signal<I18nText | null>(null);

  // -------------------------------------------------------------------- the list

  protected readonly list = resource({
    params: () => (this.enabled() ? {} : undefined),
    loader: () => this.api.shared(),
  });
  protected readonly items = computed<readonly FeedbackItem[]>(() =>
    this.list.hasValue() ? this.list.value().items : [],
  );
  protected readonly listError = computed(() =>
    this.list.status() === 'error' ? loadErrorText(this.list.error()) : null,
  );
  /** Per rating what the export says about it; a reload keeps what was filled in. */
  protected readonly drafts = linkedSignal<readonly FeedbackItem[], Drafts>({
    source: this.items,
    computation: (items, previous) =>
      Object.fromEntries(
        items.map((item) => [item.id, previous?.value[item.id] ?? newDraft(item)]),
      ),
  });
  protected readonly chosen = computed(() =>
    this.items().filter((item) => this.drafts()[item.id]?.chosen),
  );
  protected readonly allChosen = computed(() => this.chosen().length === this.items().length);
  /** An export was tried, so what is missing shows. */
  protected readonly checked = signal(false);
  protected readonly exporting = signal(false);
  protected readonly exported = signal<I18nText | null>(null);
  protected readonly actionError = signal<I18nText | null>(null);
  /** The rating whose removal waits for a confirmation. */
  protected readonly removing = signal<FeedbackItem | null>(null);

  protected readonly problemOf = draftProblem;

  constructor() {
    onGatewayReconnect(() => reloadFailed(this.settingsRes, this.list));
  }

  protected async toggle(): Promise<void> {
    if (this.switching()) return;
    this.switching.set(true);
    this.switchError.set(null);
    try {
      this.settings.set(
        await this.settingsApi.update({ 'feedback.enabled': String(!this.enabled()) }),
      );
      // The rating controls in the chat follow the capabilities.
      this.capabilities.reload();
    } catch (err) {
      this.switchError.set(settingsErrorText(err));
      // Locked meanwhile, or changed by someone else: show what holds now.
      this.settingsRes.reload();
    } finally {
      this.switching.set(false);
    }
  }

  protected patch(id: string, change: Partial<Draft>): void {
    this.exported.set(null);
    this.drafts.update((drafts) => ({ ...drafts, [id]: { ...drafts[id]!, ...change } }));
  }

  protected chooseAll(event: Event): void {
    const chosen = this.isChecked(event);
    this.exported.set(null);
    this.drafts.update((drafts) =>
      Object.fromEntries(Object.entries(drafts).map(([id, draft]) => [id, { ...draft, chosen }])),
    );
  }

  protected async export(): Promise<void> {
    const items = this.chosen();
    if (items.length === 0 || this.exporting()) return;
    const drafts = this.drafts();
    this.checked.set(true);
    this.exported.set(null);
    this.actionError.set(null);
    const incomplete = items.find((item) => draftProblem(drafts[item.id]!) !== null);
    if (incomplete) {
      this.focusNext(`expected-${incomplete.id}`);
      return;
    }
    this.exporting.set(true);
    try {
      const questions = await this.api.export({
        items: items.map(({ id }) =>
          drafts[id]!.abstain ? { id, expect: 'abstain' } : { id, expected: titlesOf(drafts[id]!) },
        ),
      });
      const today = new Date().toISOString().slice(0, 10);
      downloadJson(`polder-feedback-${today}.json`, questions, this.doc);
      this.checked.set(false);
      this.exported.set(
        i18nText('admin.feedback.export.done', { count: questions.questions.length }),
      );
    } catch (err) {
      this.failed(err);
    } finally {
      this.exporting.set(false);
    }
  }

  protected async remove(): Promise<void> {
    const item = this.removing();
    this.removing.set(null);
    if (!item) return;
    this.actionError.set(null);
    this.exported.set(null);
    try {
      await this.api.remove(item.id);
      this.list.update((answer) =>
        answer ? { items: answer.items.filter((other) => other.id !== item.id) } : answer,
      );
      // Its button is gone, so the focus goes to the top of the list.
      this.focusNext('feedback-list-title');
    } catch (err) {
      this.failed(err);
    }
  }

  protected day(item: FeedbackItem): string {
    return new Intl.DateTimeFormat(this.language.lang(), {
      dateStyle: 'medium',
      // The gateway sends midnight UTC: the day only.
      timeZone: 'UTC',
    }).format(new Date(item.createdAt));
  }

  protected isChecked(event: Event): boolean {
    return (event.target as HTMLInputElement).checked;
  }

  protected valueOf(event: Event): string {
    return (event.target as HTMLTextAreaElement | HTMLSelectElement).value;
  }

  /** A refused rating is one its user stopped sharing: the list is loaded again. */
  private failed(err: unknown): void {
    const stale = err instanceof FeedbackError && err.status === 400;
    this.actionError.set(stale ? i18nText('admin.feedback.export.stale') : feedbackErrorText(err));
    if (stale) this.list.reload();
  }

  private focusNext(id: string): void {
    afterNextRender(
      () => this.host.nativeElement.querySelector<HTMLElement>(`#${CSS.escape(id)}`)?.focus(),
      {
        injector: this.injector,
      },
    );
  }
}

function settingsErrorText(err: unknown): I18nText {
  return err instanceof AppSettingsError ? err.text : i18nText('errors.unknown');
}

/** Angular wraps what a loader threw when it is not an Error; FeedbackError is one. */
function loadErrorText(err: unknown): I18nText {
  return i18nText('admin.feedback.list.loadFailed', { reason: feedbackErrorText(err) });
}
