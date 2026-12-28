/**
 * Renders a single chat message.
 *
 * - User messages: plain text bubble, right-aligned.
 * - Assistant messages: Markdown via `<markdown>` (MarkdownComponent), with inline citation
 *   markers swapped for clickable buttons that emit `citationClick`. Two
 *   marker shapes are supported: snippet-id markers as emitted by the fusion
 *   LLM (`[filesystem-2-19]`, `[jira-3-0]`, `[confluence-1-0]`) — numbered
 *   FE-side by order of first appearance — and legacy numeric `[N]` markers
 *   from older persisted answers. A collapsible "Sources (N)" footer
 *   (SourcesListComponent) lists the underlying documents once snippets
 *   arrive with the terminal `done` event.
 *
 * A fixed gateway answer (`answerCode`, e.g. `no_results`) shows the web
 * app's own text for the code (`errors.answer.*`) instead of the English
 * fallback the gateway streamed. The `identity` text names the assistant
 * (`{{ assistant }}`, from ASSISTANT_NAME); until that name is known it
 * shows the gateway's text, which already carries it. A failed answer is not a
 * message: the chat's inline error block shows it (ChatService.errorState).
 *
 * A question that was asked of picked sources only (#480) names them under its
 * bubble: without that, the answer looks as if everything was searched. Above
 * the sources of an answer, one line per source says which period or file type
 * it read from the question (`questionFilters`, #479).
 *
 * Under a finished, stored answer the user can rate it (AnswerFeedbackComponent,
 * #299) while the `feedback` input is on; while it is off, take back a rating
 * that was shared. Those controls and the document-tool
 * result card are chunks of their own, loaded with the first message that needs
 * them.
 *
 * Once the assistant's name is known, assistant messages carry it as a small
 * label above the answer. User messages have no label.
 *
 * A finished answer that fusion could not link to any source (`uncited`)
 * gets a short note right under its text, so the reader checks it before
 * relying on it. A cancelled or interrupted answer shows its own footer
 * instead.
 *
 * The marker -> chip swap is done by string-replacing the markers with `<a>`
 * chips before handing the text to `markdown` — only where marked reads them
 * as running text, not in code (citation-markers.util.ts) — then delegating
 * click handling to the rendered chips via event delegation on the host
 * element.
 *
 * The answer is untrusted: on the chat page its raw HTML renders as text and
 * links with other schemes as their text (answer-markup.util.ts). Each time
 * the markdown is rendered, `onMarkdownReady` also turns into text every
 * http(s) link that is not one of this turn's sources and every chip that
 * this component did not make. While the answer streams there are no sources
 * yet; when they arrive, or change, the answer renders and is gated again.
 *
 * Once streaming completes and citations/snippets have arrived, a strip of
 * thumbnails is rendered below the answer for the images belonging to CITED
 * snippets only (`citations[].snippetId -> snippet.images`), deduped by id
 * and capped at 6 — deliberately narrower than the sources-list's per-source
 * cap, since this strip represents "what actually backs this answer" rather
 * than every retrieved document. Clicking a thumbnail here, or one rendered
 * by the nested `SourcesListComponent`, re-emits `imageClick` so the parent
 * chat page can drive the single shared image lightbox. An image whose
 * source the user's role no longer grants (an old answer, roles on) gets a
 * placeholder tile instead — the media route would refuse it.
 */

import {
  Component,
  DestroyRef,
  ElementRef,
  computed,
  effect,
  inject,
  input,
  linkedSignal,
  output,
  signal,
  untracked,
  viewChild,
} from '@angular/core';
import { NgComponentOutlet } from '@angular/common';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import type { Snippet, SnippetImage } from '@polder-ai/shared-types';

import { answerCodeKey } from '../i18n/error-texts';
import { type I18nText, i18nText, isI18nText } from '../i18n/i18n-text';
import { I18nTextPipe } from '../i18n/i18n-text.pipe';
import { LanguageService } from '../i18n/language.service';
import type { ChatMessage, StoredAnswer } from '../models/chat-message.model';
import {
  AGENT_REGISTRY,
  CURRENT_ACCESS,
  sourceGranted,
  sourceNameText,
} from '../services/access.util';
import { ASSISTANT_NAME } from '../services/assistant.util';
import { questionFilterText, searchedSourceName } from '../services/question-filter.util';
import { answerSourceUrls, gateAnswerLinks } from './answer-markup.util';
import {
  type CitationMarker,
  numberCitations,
  proseCitationMarkers,
  swapCitationMarkers,
} from './citation-markers.util';
import type { SnippetImageRef } from './image-lightbox.component';
import { lazyComponent } from './lazy-component.util';
import { MarkdownComponent } from './markdown.component';
import { isOwnDocument, mediaThumbSrcset, resolveMediaThumbUrl } from './source-link.util';
import { SourcesListComponent } from './sources-list.component';

/**
 * Payload of `citationClick`. `id` is set for snippet-id markers and for
 * sources-list rows (join on Snippet.id); `index` is the legacy 1-based
 * positional reference for numeric `[N]` markers in older persisted answers.
 */
export interface CitationRef {
  id?: string;
  index?: number;
}

/**
 * RAF helpers, isolated so tests can stub them. Falls back to a
 * 16 ms `setTimeout` in environments without `requestAnimationFrame` (some
 * Karma/JSDOM setups).
 */
function rafSchedule(cb: () => void): number {
  if (typeof requestAnimationFrame === 'function') {
    return requestAnimationFrame(cb);
  }
  return setTimeout(cb, 16) as unknown as number;
}
function rafCancel(handle: number): void {
  if (typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(handle);
    return;
  }
  clearTimeout(handle as unknown as ReturnType<typeof setTimeout>);
}

/** Cap on the cited-images strip below a finished answer (2.8). */
const MAX_STRIP_IMAGES = 6;

@Component({
  selector: 'pl-message',
  imports: [
    MarkdownComponent,
    NgComponentOutlet,
    SourcesListComponent,
    TranslocoPipe,
    I18nTextPipe,
  ],
  template: `
    @switch (message().role) {
      @case ('user') {
        <article class="msg msg-user" data-testid="msg-user">
          <div class="bubble user-bubble">{{ message().content }}</div>
          @if (pickedText(); as picked) {
            <p class="picked" data-testid="msg-picks">{{ picked | plText }}</p>
          }
        </article>
      }
      @default {
        <article
          class="msg msg-assistant"
          data-testid="msg-assistant"
          (click)="onHostClick($event)"
        >
          <div class="bubble assistant-bubble">
            @if (assistantName(); as author) {
              <div class="msg-author" data-testid="msg-author">{{ author }}</div>
            }
            @if (isDocumentToolResult() && message().documentToolResult; as docResult) {
              @if (resultCard.failed()) {
                <p class="fixed-answer" data-testid="doc-tool-result-failed">
                  {{ 'chat.documentResult.notLoaded' | transloco }}
                </p>
              } @else {
                <ng-container
                  [ngComponentOutlet]="resultCard.type()"
                  [ngComponentOutletInputs]="{
                    result: docResult,
                    toolLabel: message().documentToolLabel ?? null,
                    fields: message().documentToolFields ?? null,
                    fileName: message().documentFileName ?? null,
                  }"
                />
              }
            } @else if (message().answerCode && !message().streaming) {
              <p class="fixed-answer" data-testid="msg-fixed-answer">
                @if (fixedAnswerKey(); as key) {
                  {{ key | transloco: fixedAnswerParams() }}
                } @else {
                  {{ message().content }}
                }
              </p>
              @if (missingText(); as missing) {
                <p class="filter-line" data-testid="msg-missing">{{ missing | plText }}</p>
              }
              @for (filter of filterTexts(); track $index) {
                <p class="filter-line" data-testid="msg-filter">{{ filter | plText }}</p>
              }
            } @else {
              <markdown [data]="throttledRendered()" (ready)="onMarkdownReady($event)" />
              @if (showUncitedNote()) {
                <p class="uncited-note" data-testid="msg-uncited" role="note">
                  {{ 'chat.message.uncited' | transloco }}
                </p>
              }
              @if (citedImages().length > 0) {
                <div
                  class="image-strip"
                  data-testid="msg-image-strip"
                  [attr.aria-label]="'chat.message.imageStrip' | transloco"
                >
                  @for (ref of citedImages(); track ref.image.id) {
                    @if (mediaGranted(ref.snippet.source)) {
                      <button
                        type="button"
                        class="strip-thumb"
                        [attr.aria-label]="
                          'chat.image.open' | transloco: { name: ref.image.fileName || '' }
                        "
                        (click)="onImageClick(ref)"
                      >
                        <img
                          [src]="mediaSrc(ref.image)"
                          [srcset]="mediaSrcset(ref.image)"
                          [alt]="ref.image.fileName || ('chat.image.alt' | transloco)"
                          loading="lazy"
                          (error)="onImgError($event)"
                        />
                      </button>
                    } @else {
                      <span class="strip-thumb thumb-unavailable" data-testid="image-unavailable">
                        {{ 'chat.image.unavailable' | transloco }}
                      </span>
                    }
                  }
                </div>
              }
              @for (filter of filterTexts(); track $index) {
                <p class="filter-line" data-testid="msg-filter">{{ filter | plText }}</p>
              }
              @if (showSources()) {
                <pl-sources-list
                  [snippets]="message().snippets!"
                  [numbering]="citationNumbers()"
                  (openSnippet)="citationClick.emit({ id: $event.id })"
                  (openImage)="imageClick.emit($event)"
                />
              }
            }
            @if (message().cancelled) {
              <div class="cancelled-footer" data-testid="msg-cancelled">
                {{ 'chat.message.cancelled' | transloco }}
              </div>
            } @else if (message().interrupted) {
              <div class="cancelled-footer" data-testid="msg-interrupted" role="note">
                {{ 'chat.message.interrupted' | transloco }}
              </div>
            }
            @if (ratedAnswer(); as answer) {
              <ng-container
                [ngComponentOutlet]="feedbackControls.type()"
                [ngComponentOutletInputs]="{
                  answer,
                  feedback: message().feedback ?? null,
                  offered: feedback(),
                }"
              />
            }
          </div>
        </article>
      }
    }
  `,
  styles: [
    `
      .msg {
        display: flex;
        margin-bottom: 18px;
      }
      .msg-user {
        flex-direction: column;
        align-items: flex-end;
      }
      .msg-assistant {
        justify-content: flex-start;
      }
      .bubble {
        max-width: min(720px, 80%);
        padding: 12px 16px;
        border-radius: 12px;
        line-height: 1.6;
        font-size: 0.95rem;
      }
      .user-bubble {
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
        border: 1px solid var(--pl-border);
        white-space: pre-wrap;
      }
      .assistant-bubble {
        background: transparent;
        color: var(--pl-fg);
        padding-left: 4px;
        padding-right: 4px;
      }
      .assistant-bubble :first-child {
        margin-top: 0;
      }
      .assistant-bubble :last-child {
        margin-bottom: 0;
      }

      .msg-author {
        margin-bottom: 4px;
        color: var(--pl-fg-muted);
        font-size: 0.78rem;
        font-weight: 600;
        line-height: 1.4;
      }

      .fixed-answer {
        margin: 0;
        line-height: 1.65;
      }

      /* Text, not color, carries the warning; the bar only groups it with the answer. */
      .uncited-note {
        margin: 10px 0 0;
        padding: 4px 0 4px 10px;
        border-left: 3px solid var(--pl-border);
        color: var(--pl-fg-muted);
        font-size: 0.8rem;
        line-height: 1.5;
      }

      .picked {
        max-width: min(720px, 80%);
        margin: 4px 4px 0;
        color: var(--pl-fg-muted);
        font-size: 0.8rem;
        line-height: 1.4;
        text-align: right;
      }
      .filter-line {
        margin: 10px 0 0;
        color: var(--pl-fg-muted);
        font-size: 0.82rem;
        line-height: 1.5;
      }
      .filter-line + .filter-line {
        margin-top: 2px;
      }

      .cancelled-footer {
        margin-top: 10px;
        padding-top: 8px;
        border-top: 1px dashed var(--pl-border);
        color: var(--pl-fg-muted);
        font-size: 0.8rem;
        font-style: italic;
      }
      .image-strip {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        margin-top: 12px;
      }
      .strip-thumb {
        flex: none;
        width: 88px;
        height: 66px;
        padding: 0;
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        background: var(--pl-bg-muted);
        cursor: pointer;
        overflow: hidden;
      }
      .strip-thumb:hover,
      .strip-thumb:focus-visible {
        border-color: var(--pl-accent);
      }
      .strip-thumb img {
        display: block;
        width: 100%;
        height: 100%;
        object-fit: cover;
      }
      /* An image whose source the user's role no longer grants (an old
         answer): a quiet tile of the same size instead of a broken image. */
      .thumb-unavailable {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        padding: 4px;
        cursor: default;
        text-align: center;
        font-size: 0.7rem;
        line-height: 1.25;
        color: var(--pl-fg-muted);
      }

      /*
       * Inline citation marker rendered inside the markdown output.
       * Styled here (not in markdown CSS) so the host-level <markdown> can
       * still reflow with default typography.
       */
      .assistant-bubble ::ng-deep .pl-citation-marker {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-width: 22px;
        height: 22px;
        padding: 0 6px;
        margin: 0 2px;
        border: 1px solid var(--pl-border);
        background: var(--pl-bg-muted);
        color: var(--pl-accent);
        border-radius: 6px;
        font-size: 0.78rem;
        font-weight: 600;
        cursor: pointer;
        line-height: 1;
        vertical-align: baseline;
        text-decoration: none;
      }
      .assistant-bubble ::ng-deep .pl-citation-marker:hover,
      .assistant-bubble ::ng-deep .pl-citation-marker:focus-visible {
        background: var(--pl-hover);
      }
      /* The shared focus ring (also in external answers), right against the
         chip: it sits in running text, with only 2px of margin to the words
         around it. The chip's border next to it is --pl-border (ring 9.9:1
         light, 5.6:1 dark). */
      .assistant-bubble ::ng-deep .pl-citation-marker:focus-visible {
        outline-offset: 0;
      }
    `,
  ],
})
export class MessageComponent {
  private readonly host = inject(ElementRef<HTMLElement>);
  private readonly destroyRef = inject(DestroyRef);
  private readonly access = inject(CURRENT_ACCESS);
  protected readonly assistantName = inject(ASSISTANT_NAME);
  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);
  private readonly agents = inject(AGENT_REGISTRY);

  readonly message = input.required<ChatMessage>();
  /** The user may rate answers (#299). */
  readonly feedback = input<boolean>(false);
  readonly citationClick = output<CitationRef>();
  readonly imageClick = output<SnippetImageRef>();

  /**
   * Throttled mirror of `renderedContent()`. While streaming, we
   * coalesce token bursts into a single per-frame flush so MarkdownComponent
   * re-parses ~at most once per animation frame instead of once per token.
   * When streaming finishes, the final value is committed synchronously so
   * the user always sees the complete answer.
   *
   * Test seam: incrementing `_renderCount` lets specs assert flush behaviour
   * (≤ N re-renders during a 100-token burst).
   */
  private readonly _throttledRendered = signal<string>('');
  readonly throttledRendered = this._throttledRendered.asReadonly();
  /** Test seam — number of times the markdown signal has been flushed. */
  private readonly _renderCount = signal<number>(0);
  readonly renderCount = this._renderCount.asReadonly();
  private rafHandle: number | null = null;

  /** The rendered answer, to render it again when the sources change. */
  private readonly markdownView = viewChild(MarkdownComponent);

  /** Http(s) URLs of this turn's sources: the only absolute links the answer may keep. */
  private readonly sourceUrls = computed<ReadonlySet<string>>(
    () => answerSourceUrls(this.message().snippets),
    { equal: (a, b) => a.size === b.size && [...a].every((url) => b.has(url)) },
  );

  /** True when this assistant message renders a document-tool result card. */
  readonly isDocumentToolResult = computed<boolean>(() => {
    const m = this.message();
    return m.role === 'assistant' && m.kind === 'document-tool-result' && !!m.documentToolResult;
  });
  protected readonly resultCard = lazyComponent(this.isDocumentToolResult, () =>
    import('./document-tool-result/document-tool-result.component').then(
      (m) => m.DocumentToolResultComponent,
    ),
  );

  /** The rating was shared, also once it is taken back: the controls then say so. */
  private readonly wasShared = linkedSignal<boolean, boolean>({
    source: () => this.message().feedback?.shared === true,
    computation: (shared, previous) => shared || previous?.value === true,
  });
  /** The stored answer whose rating the user can change, or null: only one that finished. */
  protected readonly ratedAnswer = computed<StoredAnswer | null>(() => {
    const m = this.message();
    return (this.feedback() || this.wasShared()) && !m.streaming && !m.cancelled && !m.interrupted
      ? (m.stored ?? null)
      : null;
  });
  /** Without its chunk an answer has no controls; nothing else depends on them. */
  protected readonly feedbackControls = lazyComponent(
    () => this.ratedAnswer() !== null,
    () =>
      import('./answer-feedback/answer-feedback.component').then((m) => m.AnswerFeedbackComponent),
  );

  /**
   * Translation key of a fixed gateway answer (`answerCode`), e.g. no
   * results. Empty for `identity` while the assistant's name is unknown: the
   * message then shows the gateway's own text, which names the assistant.
   */
  readonly fixedAnswerKey = computed<string>(() => {
    const code = this.message().answerCode;
    if (!code || (code === 'identity' && !this.assistantName())) {
      return '';
    }
    return answerCodeKey(code);
  });

  /** Parameters of the fixed answer texts: the assistant's name. */
  readonly fixedAnswerParams = computed<Record<string, string>>(() => ({
    assistant: this.assistantName() ?? '',
  }));

  constructor() {
    // Coalesce per-token re-parse into per-frame flushes during
    // streaming, then snap to the final content on completion.
    effect(() => {
      const content = this.renderedContent();
      const m = this.message();
      const isStreaming = m.role === 'assistant' && m.streaming === true;

      if (!isStreaming) {
        // Cancel any pending RAF and commit immediately.
        if (this.rafHandle !== null) {
          rafCancel(this.rafHandle);
          this.rafHandle = null;
        }
        if (this._throttledRendered() !== content) {
          this._throttledRendered.set(content);
          this._renderCount.update((n) => n + 1);
        }
        return;
      }

      // Streaming path: schedule one RAF flush; later token signals will
      // coalesce into the same pending frame.
      if (this.rafHandle !== null) {
        return;
      }
      this.rafHandle = rafSchedule(() => {
        this.rafHandle = null;
        // Re-read inside the frame so we publish the LATEST content snapshot
        // produced between the schedule and the flush.
        const latest = this.renderedContent();
        this._throttledRendered.set(latest);
        this._renderCount.update((n) => n + 1);
      });
    });

    // The sources arrive with the done event, mostly without a change to the
    // text, so the markdown does not render again by itself. Render again
    // whenever they change, so the link gate runs against the new sources: a
    // link it turned into text may be a source now, and one it kept may no
    // longer be.
    effect(() => {
      this.sourceUrls();
      untracked(() => this.markdownView()?.render(this.throttledRendered()));
    });

    this.destroyRef.onDestroy(() => {
      if (this.rafHandle !== null) {
        rafCancel(this.rafHandle);
        this.rafHandle = null;
      }
    });
  }

  /**
   * Ids that may become chips. While streaming (snippets not yet delivered)
   * every well-formed marker qualifies; once the done event attached the
   * snippets, only ids with an actual snippet do — a hallucinated id then
   * stays literal text instead of becoming a dead chip.
   */
  private readonly chipableIds = computed<ReadonlySet<string> | null>(() => {
    const m = this.message();
    if (m.role !== 'assistant' || m.streaming === true || !m.snippets) {
      return null; // null = no filter yet
    }
    return new Set(m.snippets.map((s) => s.id));
  });

  /** The answer text; null for user and error messages. */
  private readonly answerText = computed<string | null>(() => {
    const m = this.message();
    return m.role === 'assistant' ? m.content : null;
  });

  /**
   * The citation markers marked renders as running text, in order — markers
   * in code are not citations. Shared by the numbering and the chip swap
   * below, and keyed on the text alone, so the done event (which only adds
   * the snippets) does not scan the answer again.
   */
  private readonly proseMarkers = computed<CitationMarker[]>(() => {
    const text = this.answerText();
    return text === null ? [] : proseCitationMarkers(text);
  });

  /**
   * Compact chip number per distinct snippet-id marker, assigned by order of
   * first appearance in the answer's prose, so the sources list numbers
   * exactly the chips the reader sees.
   */
  readonly citationNumbers = computed<ReadonlyMap<string, number>>(() =>
    numberCitations(this.proseMarkers(), this.chipableIds()),
  );

  /**
   * The "not linked to a source" note: a finished model answer flagged
   * `uncited`. Never on a fixed gateway answer, and a cancelled or
   * interrupted answer keeps only its own footer.
   */
  readonly showUncitedNote = computed<boolean>(() => {
    const m = this.message();
    return (
      m.role === 'assistant' &&
      m.uncited === true &&
      m.streaming !== true &&
      !m.answerCode &&
      !m.cancelled &&
      !m.interrupted
    );
  });

  /** The sources a question was asked of, when the user picked them (#480). */
  protected readonly pickedText = computed<I18nText | null>(() => {
    const picks = this.message().ask?.picks;
    if (!picks?.length) {
      return null;
    }
    const lang = this.language.lang();
    const names = picks.map((id) => {
      const name = searchedSourceName(id, this.agents());
      return isI18nText(name) ? this.i18n.translate<string>(name.key) : String(name);
    });
    return i18nText('chat.message.picked', {
      sources: new Intl.ListFormat(lang, { type: 'conjunction' }).format(names),
    });
  });

  /** Under a fixed answer: the sources, or files of the chat, that could not be used (#537). */
  protected readonly missingText = computed<I18nText | null>(() => {
    const missing = this.message().missingSources;
    if (!missing?.length) {
      return null;
    }
    const lang = this.language.lang();
    const translate = (key: string): string => this.i18n.translate<string>(key);
    const names = missing.map((id) =>
      id === 'conversation' || id === 'incognito'
        ? translate('chat.message.chatFiles')
        : sourceNameText(translate, id, this.agents()),
    );
    return i18nText('chat.message.missingSources', {
      sources: new Intl.ListFormat(lang, { type: 'conjunction' }).format(names),
    });
  });

  /** What each source read from the question and filtered on (#479). */
  protected readonly filterTexts = computed<I18nText[]>(() => {
    const lang = this.language.lang();
    return (this.message().questionFilters ?? []).map((filter) =>
      questionFilterText(filter, lang, this.agents()),
    );
  });

  /** Sources-list footer: only once the done event delivered the snippets. */
  readonly showSources = computed<boolean>(() => {
    const m = this.message();
    return m.role === 'assistant' && m.streaming !== true && (m.snippets?.length ?? 0) > 0;
  });

  /**
   * Images from CITED snippets only, in citation order, deduped by image id,
   * capped at 6. Empty (and thus hidden) until streaming has finished and
   * both `citations` and `snippets` have arrived — old persisted messages
   * without either field, or without `Snippet.images`, simply render no
   * strip (optional-field guards throughout).
   */
  readonly citedImages = computed<SnippetImageRef[]>(() => {
    const m = this.message();
    if (m.role !== 'assistant' || m.streaming === true) {
      return [];
    }
    const snippets = m.snippets;
    const citations = m.citations;
    if (!snippets || snippets.length === 0 || !citations || citations.length === 0) {
      return [];
    }
    const bySnippetId = new Map(snippets.map((s) => [s.id, s] as const));
    const result: SnippetImageRef[] = [];
    const seenImageIds = new Set<string>();
    const seenSnippetIds = new Set<string>();
    for (const citation of citations) {
      if (seenSnippetIds.has(citation.snippetId)) {
        continue;
      }
      seenSnippetIds.add(citation.snippetId);
      const snippet = bySnippetId.get(citation.snippetId);
      if (!snippet?.images || isOwnDocument(snippet)) {
        continue;
      }
      for (const image of snippet.images) {
        if (seenImageIds.has(image.id)) {
          continue;
        }
        seenImageIds.add(image.id);
        result.push({ image, snippet });
        if (result.length >= MAX_STRIP_IMAGES) {
          return result;
        }
      }
    }
    return result;
  });

  /**
   * Pre-process assistant content: swap citation markers for clickable
   * `<a class="pl-citation-marker">` chips that MarkdownComponent passes through
   * Angular's DomSanitizer, carrying the marker reference in the href fragment
   * (`#cite-id-<snippetId>` / `#cite-idx-<N>`; see swapCitationMarkers). The
   * delegated click handler parses it back and prevents the default fragment
   * navigation.
   *
   * Only prose is rewritten: markers that marked renders as code — in fenced
   * or indented code blocks (including the unclosed one still streaming),
   * inline code spans or raw `<code>` HTML — or inside a URL stay literal, so
   * `arr[0]` in code never turns into a chip.
   */
  readonly renderedContent = computed(() => {
    const m = this.message();
    if (m.role !== 'assistant') {
      return m.content;
    }
    // Read the language so the chips' labels follow a language switch.
    this.language.lang();
    return swapCitationMarkers(m.content, this.proseMarkers(), this.citationNumbers(), (n) =>
      this.i18n.translate('chat.citation.label', { n }),
    );
  });

  /**
   * After each render of the answer: http(s) links that are not this turn's
   * sources, and chips this component did not make, become their text
   * (gateAnswerLinks). `root` is the element the answer was rendered into
   * (the payload of `<markdown>`'s `ready`).
   */
  onMarkdownReady(root: HTMLElement): void {
    if (!root) {
      // Never skip the gate silently: an answer rendered without it keeps every link.
      throw new Error('MessageComponent: the rendered answer has no element to gate');
    }
    gateAnswerLinks(root, this.sourceUrls(), (chip) => this.claimChip(chip));
  }

  /**
   * True for a chip that renderedContent made: its reference and number are
   * this answer's. Its label is set again, so the text of the chip itself
   * decides nothing beyond the number.
   */
  private claimChip(chip: HTMLAnchorElement): boolean {
    const href = chip.getAttribute('href') ?? '';
    const id = /^#cite-id-(.+)$/.exec(href)?.[1];
    const index = /^#cite-idx-(\d+)$/.exec(href)?.[1];
    const n =
      id !== undefined
        ? this.citationNumbers().get(id)
        : index !== undefined
          ? Number(index)
          : undefined;
    if (n === undefined || chip.textContent !== String(n)) {
      return false;
    }
    const label = this.i18n.translate('chat.citation.label', { n });
    chip.setAttribute('aria-label', label);
    chip.setAttribute('title', label);
    return true;
  }

  /**
   * Event-delegated handler: detects clicks on rendered citation chips,
   * decodes the marker reference from the href fragment, and re-emits a
   * typed `citationClick` — by snippet id for id-style markers, by 1-based
   * index for legacy numeric markers.
   */
  onHostClick(event: MouseEvent): void {
    const target = event.target as HTMLElement | null;
    if (!target) {
      return;
    }
    const chip = target.closest('.pl-citation-marker') as HTMLElement | null;
    if (!chip) {
      return;
    }
    const href = chip.getAttribute('href') ?? '';
    const idMatch = /^#cite-id-(.+)$/.exec(href);
    if (idMatch) {
      event.preventDefault();
      this.citationClick.emit({ id: idMatch[1] });
      return;
    }
    const idxMatch = /^#cite-idx-(\d+)$/.exec(href);
    if (idxMatch) {
      event.preventDefault();
      this.citationClick.emit({ index: Number(idxMatch[1]) });
    }
  }

  /** Same signature as in SourcesListComponent and CitationPanelComponent:
   *  takes the image itself, not its SnippetImageRef wrapper. */
  /** Tile source: the downscaled variant, never the original (96 px tiles). */
  mediaSrc(image: SnippetImage): string {
    return resolveMediaThumbUrl(image.url);
  }

  mediaSrcset(image: SnippetImage): string {
    return mediaThumbSrcset(image.url);
  }

  onImageClick(ref: SnippetImageRef): void {
    this.imageClick.emit(ref);
  }

  /** False for an image whose source the user's role does not grant (roles on). */
  mediaGranted(source: Snippet['source']): boolean {
    return sourceGranted(this.access(), source);
  }

  /** Hides the whole tile (not just the broken <img>) when a thumbnail 404s. */
  onImgError(event: Event): void {
    const img = event.target as HTMLElement;
    const tile = img.closest('.strip-thumb') as HTMLElement | null;
    if (tile) {
      tile.style.display = 'none';
    }
  }
}
