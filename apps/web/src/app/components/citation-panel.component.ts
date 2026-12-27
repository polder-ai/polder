/**
 * Slide-in side panel that displays a single Snippet's full text + source link.
 *
 * Triggered when the user clicks an inline `[N]` citation marker rendered by
 * `MessageComponent`. Visibility follows the two-way `snippet` model
 * (`[(snippet)]`): the parent chat page opens the panel by setting it, the
 * close button clears it.
 *
 * Two layouts, picked by the parent through `modal` (the page knows its
 * breakpoints):
 *   - Column (wide screens, `modal` false): a complementary region in a
 *     layout column of its own next to the answer, which narrows while the
 *     panel is open, so it covers nothing (WCAG 2.4.11). Focus stays where
 *     it is; a polite announcement says the source opened beside the
 *     answer, and Escape closes the panel while focus is inside it.
 *   - Overlay (narrow screens, `modal` true): the panel slides over the page
 *     on a dimmed backdrop and behaves as a modal dialog: focus moves to its
 *     close button, Tab and Shift+Tab stay inside it, and Escape or a click
 *     on the backdrop closes it.
 * Closing returns focus to the control that opened the panel (the citation
 * chip) when focus was inside the panel. When that control has gone, as
 * when the page closes the panel because another conversation replaced the
 * one it belonged to, focus goes to the page's main region instead of being
 * dropped. A modal layer opened over the panel, such as the image lightbox,
 * is the topmost one: while it is open the panel leaves Escape and Tab to
 * it, so Escape closes that layer first.
 *
 * When the snippet carries `images`, they are rendered below the snippet
 * text as slightly larger thumbnails (vs. the sources-list row) with their
 * fileName/caption underneath — the caption may be an OCR excerpt, so it is
 * clamped to 2 lines. Clicking a thumbnail emits `openImage` so the parent
 * can drive the shared image lightbox.
 */

import {
  Component,
  DOCUMENT,
  ElementRef,
  afterRenderEffect,
  computed,
  inject,
  input,
  model,
  output,
  signal,
  untracked,
  viewChild,
} from '@angular/core';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import type { Snippet, SnippetImage } from '@polder-ai/shared-types';

import { LanguageService } from '../i18n/language.service';
import {
  AGENT_REGISTRY,
  CURRENT_ACCESS,
  sourceGranted,
  sourceNameText,
} from '../services/access.util';
import { currentFocus, restoreFocus, trapTabKey } from './dialog-focus.util';
import type { SnippetImageRef } from './image-lightbox.component';
import {
  filesystemHref,
  isOwnDocument,
  mediaThumbSrcset,
  resolveMediaThumbUrl,
} from './source-link.util';

@Component({
  selector: 'pl-citation-panel',
  host: {
    '[class.panel-column]': '!modal()',
    '(document:keydown)': 'onDocumentKeydown($event)',
  },
  imports: [TranslocoPipe],
  template: `
    <!-- Always present, so screen readers pick up the text once it changes
         (a live region that arrives with its text is often missed). -->
    <span class="visually-hidden" aria-live="polite" data-testid="citation-panel-live">{{
      announcement()
    }}</span>
    @if (snippet(); as s) {
      @if (modal()) {
        <div
          class="backdrop"
          data-testid="citation-panel-backdrop"
          animate.enter="backdrop-enter"
          animate.leave="backdrop-leave"
          (click)="close()"
        ></div>
      }
      <!-- tabindex="-1": a click on its text keeps focus in the panel. -->
      <aside
        #panel
        class="panel"
        [attr.role]="modal() ? 'dialog' : null"
        [attr.aria-modal]="modal() ? 'true' : null"
        [attr.aria-label]="'chat.citationPanel.label' | transloco"
        tabindex="-1"
        animate.enter="panel-enter"
        animate.leave="panel-leave"
      >
        <header class="panel-header">
          <span class="panel-title">{{ 'chat.citationPanel.title' | transloco }}</span>
          <button
            #closeBtn
            type="button"
            class="panel-close"
            [attr.aria-label]="'chat.citationPanel.closeLabel' | transloco"
            (click)="close()"
          >
            {{ 'common.actions.close' | transloco }}
          </button>
        </header>
        <div class="panel-body">
          <h3 class="snippet-title">{{ s.title }}</h3>
          <div class="snippet-meta">
            <span class="snippet-source">{{ sourceLabel() }}</span>
            @if (openHref()) {
              <a class="snippet-link" [href]="openHref()" target="_blank" rel="noopener noreferrer">
                {{ 'chat.sources.openSource' | transloco }}
              </a>
            }
          </div>
          @if (filePath()) {
            <div class="snippet-path">
              <code class="path-text" [title]="filePath()">{{ filePath() }}</code>
              <button type="button" class="path-copy" (click)="copyPath()">
                {{ (copied() ? 'chat.sources.copied' : 'chat.sources.copyPath') | transloco }}
              </button>
            </div>
            @if (fileModified()) {
              <div class="snippet-date">
                {{ 'chat.citationPanel.lastModified' | transloco: { date: fileModified() } }}
              </div>
            }
          }
          <p class="snippet-text">{{ s.text }}</p>
          @if (images().length > 0) {
            <div class="snippet-images" [attr.aria-label]="'chat.sources.images' | transloco">
              @for (image of images(); track image.id) {
                @if (mediaGranted()) {
                  <button
                    type="button"
                    class="image-card"
                    [attr.aria-label]="
                      'chat.image.open' | transloco: { name: image.fileName || '' }
                    "
                    (click)="onImageClick(image)"
                  >
                    <img
                      class="image-thumb"
                      [src]="mediaSrc(image)"
                      [srcset]="mediaSrcset(image)"
                      [alt]="image.fileName || ('chat.image.alt' | transloco)"
                      loading="lazy"
                      (error)="onImgError($event)"
                    />
                    @if (image.fileName) {
                      <span class="image-filename">{{ image.fileName }}</span>
                    }
                    @if (image.caption) {
                      <span class="image-caption">{{ image.caption }}</span>
                    }
                  </button>
                } @else {
                  <div class="image-card image-card-unavailable" data-testid="image-unavailable">
                    <span class="image-thumb thumb-unavailable">{{
                      'chat.image.unavailable' | transloco
                    }}</span>
                    @if (image.fileName) {
                      <span class="image-filename">{{ image.fileName }}</span>
                    }
                  </div>
                }
              }
            </div>
          }
        </div>
      </aside>
    }
  `,
  styles: [
    `
      /* Overlay (the default): 100dvh follows the visible viewport as mobile
         browser toolbars show and hide, so the panel's bottom (and its
         scroll end) stay on screen. Above the sticky offline banner (50),
         like the drawer, so the dialog and its backdrop cover the page. */
      .panel {
        position: fixed;
        top: 0;
        right: 0;
        height: 100dvh;
        width: min(420px, 90vw);
        background: var(--pl-bg);
        border-left: 1px solid var(--pl-border);
        box-shadow: -4px 0 16px rgba(0, 0, 0, 0.06);
        display: flex;
        flex-direction: column;
        z-index: 70;
      }
      /* Only a click target that keeps focus in the panel, never a Tab stop. */
      .panel:focus {
        outline: none;
      }
      /* Overlay only: dims the page the dialog covers; a click closes it. */
      .backdrop {
        position: fixed;
        inset: 0;
        background: rgba(0, 0, 0, 0.35);
        z-index: 60;
      }
      /* Column (wide screens): the host is the page's grid item, as wide as
         the panel while it is shown; it clips the slide, so the page never
         scrolls sideways. The panel is part of the layout, not floating. */
      :host(.panel-column) {
        display: flex;
        flex-direction: column;
        min-height: 0;
        overflow: hidden;
      }
      :host(.panel-column) .panel {
        position: static;
        flex: 1;
        min-height: 0;
        height: auto;
        width: 420px;
        box-shadow: none;
      }
      /* animate.enter / animate.leave classes: slide in from the right edge
         and back out along the same keyframes (reversed, so the ease-out
         becomes an ease-in); the backdrop fades in step. The leave keeps its
         end state until Angular removes the element, and ignores clicks
         meanwhile. In the column, the page keeps the panel's column until
         the slide-out has ended. */
      .panel-enter {
        animation: pl-slide-in 180ms ease-out;
      }
      .panel-leave {
        animation: pl-slide-in 160ms ease-out reverse forwards;
        pointer-events: none;
      }
      @keyframes pl-slide-in {
        from {
          transform: translateX(100%);
        }
        to {
          transform: translateX(0);
        }
      }
      .backdrop-enter {
        animation: pl-panel-backdrop-fade 180ms ease-out;
      }
      .backdrop-leave {
        animation: pl-panel-backdrop-fade 160ms ease-out reverse forwards;
        pointer-events: none;
      }
      @keyframes pl-panel-backdrop-fade {
        from {
          opacity: 0;
        }
        to {
          opacity: 1;
        }
      }
      @media (prefers-reduced-motion: reduce) {
        .panel-enter,
        .panel-leave,
        .backdrop-enter,
        .backdrop-leave {
          animation: none;
        }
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
      .panel-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 14px 18px;
        border-bottom: 1px solid var(--pl-border);
      }
      .panel-title {
        font-weight: 600;
        color: var(--pl-fg);
      }
      .panel-close {
        background: transparent;
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 4px 10px;
        border-radius: 6px;
        cursor: pointer;
        font-size: 0.82rem;
      }
      .panel-close:hover {
        background: var(--pl-hover);
      }
      .panel-body {
        flex: 1;
        overflow-y: auto;
        padding: 18px;
      }
      .snippet-title {
        margin: 0 0 8px;
        font-size: 1rem;
        color: var(--pl-fg);
      }
      .snippet-meta {
        display: flex;
        gap: 12px;
        align-items: center;
        margin-bottom: 16px;
        font-size: 0.85rem;
      }
      .snippet-source {
        color: var(--pl-fg-muted);
        text-transform: capitalize;
      }
      .snippet-link {
        color: var(--pl-accent);
      }
      .snippet-text {
        white-space: pre-wrap;
        line-height: 1.6;
        color: var(--pl-fg);
        font-size: 0.92rem;
      }
      .snippet-images {
        display: flex;
        flex-wrap: wrap;
        gap: 10px;
        margin-top: 16px;
        padding-top: 14px;
        border-top: 1px solid var(--pl-border);
      }
      .image-card {
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        width: 132px;
        padding: 0;
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        background: var(--pl-bg-muted);
        cursor: pointer;
        overflow: hidden;
        text-align: left;
        font: inherit;
      }
      .image-card:hover,
      .image-card:focus-visible {
        border-color: var(--pl-accent);
      }
      .image-thumb {
        display: block;
        width: 100%;
        height: 96px;
        object-fit: cover;
      }
      .image-card-unavailable {
        cursor: default;
      }
      .image-card-unavailable:hover {
        border-color: var(--pl-border);
      }
      /* An image whose source the user's role no longer grants (an old
         answer): a quiet tile of the same size instead of a broken image. */
      .thumb-unavailable {
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 4px;
        cursor: default;
        text-align: center;
        font-size: 0.7rem;
        line-height: 1.25;
        color: var(--pl-fg-muted);
      }
      .image-filename {
        margin: 6px 8px 0;
        max-width: calc(100% - 16px);
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        font-size: 0.74rem;
        font-weight: 600;
        color: var(--pl-fg);
        font-family: var(--pl-font-mono);
      }
      .image-caption {
        margin: 2px 8px 8px;
        font-size: 0.72rem;
        line-height: 1.4;
        color: var(--pl-fg-muted);
        display: -webkit-box;
        -webkit-line-clamp: 2;
        -webkit-box-orient: vertical;
        overflow: hidden;
      }
    `,
  ],
})
export class CitationPanelComponent {
  /** The snippet on show; `null` = closed. Closing clears it for the parent. */
  readonly snippet = model<Snippet | null>(null);
  /**
   * True: a modal overlay on a backdrop (narrow screens). False: a region in
   * the page's own column beside the answer (wide screens).
   */
  readonly modal = input(true);
  readonly openImage = output<SnippetImageRef>();

  private readonly document = inject(DOCUMENT);
  private readonly host: ElementRef<HTMLElement> = inject(ElementRef);
  private readonly access = inject(CURRENT_ACCESS);
  private readonly agents = inject(AGENT_REGISTRY);
  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);
  private readonly panel = viewChild<ElementRef<HTMLElement>>('panel');
  private readonly closeBtn = viewChild<ElementRef<HTMLButtonElement>>('closeBtn');
  /** The control that opened (or last re-pointed) the panel, to return focus to. */
  private opener: HTMLElement | null = null;
  /** True from the render that showed the panel until the one that closed it. */
  private shown = false;

  /** Images of the snippet; a project document (or a file of this chat) shows none in beta.1. */
  readonly images = computed<SnippetImage[]>(() => {
    const s = this.snippet();
    return s && !isOwnDocument(s) ? (s.images ?? []) : [];
  });

  /** False when the user's role does not grant the snippet's source (roles on): placeholders then. */
  readonly mediaGranted = computed<boolean>(() => {
    const s = this.snippet();
    return !s || sourceGranted(this.access(), s.source);
  });

  /**
   * Said by the live region when the panel opens beside the answer: focus
   * stays on the chip there, so nothing else would tell a screen reader. The
   * modal overlay needs no words, as focus moves into it.
   */
  protected readonly announcement = computed<string>(() => {
    const s = this.snippet();
    this.language.lang();
    return s && !this.modal()
      ? this.i18n.translate('chat.citationPanel.openedBeside', { title: s.title })
      : '';
  });

  constructor() {
    // Focus follows the panel, after the render that opened, re-pointed,
    // switched or closed it (see followFocus).
    afterRenderEffect(() => {
      const open = this.snippet() !== null;
      const modal = this.modal();
      const closeBtn = this.closeBtn()?.nativeElement;
      untracked(() => this.followFocus(open, modal, closeBtn));
    });
  }

  readonly sourceLabel = computed(() => {
    const s = this.snippet();
    if (!s) {
      return '';
    }
    this.language.lang();
    switch (s.source) {
      case 'confluence':
        return this.i18n.translate('common.sources.confluence');
      case 'jira':
        return this.i18n.translate('common.sources.jira');
      case 'filesystem':
        return this.i18n.translate('chat.sources.type.filesystem');
      case 'project':
        return this.i18n.translate('common.sources.project');
      case 'conversation':
        return this.i18n.translate('common.sources.conversation');
      case 'incognito':
        return this.i18n.translate('common.sources.incognito');
      default:
        // Any other agent (ADR 0025): its display name from the registry.
        return sourceNameText((k) => this.i18n.translate(k), s.source, this.agents());
    }
  });

  /** Filesystem hits carry the human-readable path in metadata.path —
   * shown with a copy button because browsers block https->file: clicks. */
  readonly filePath = computed(() => {
    const s = this.snippet();
    if (!s || s.source !== 'filesystem') {
      return '';
    }
    return (s.metadata?.['path'] as string) ?? '';
  });

  /** "Open source" href: filesystem sources link the bare drive-path form
   * (X:/share/…) instead of file:/// (see filesystemHref); other sources use
   * the agent-provided url unchanged. */
  readonly openHref = computed(() => {
    const s = this.snippet();
    if (!s || isOwnDocument(s)) {
      // A project document (or a file of this chat) has no link to the original in beta.1.
      return '';
    }
    if (s.source === 'filesystem') {
      return filesystemHref(this.filePath(), s.url);
    }
    return s.url;
  });

  readonly fileModified = computed(() => {
    const s = this.snippet();
    if (!s || s.source !== 'filesystem') {
      return '';
    }
    return (s.metadata?.['modified_at'] as string) ?? '';
  });

  readonly copied = signal(false);

  close(): void {
    this.snippet.set(null);
  }

  /**
   * Document-level keydown (host listener). Overlay: Escape closes, Tab
   * stays in the dialog. Column: Escape closes while focus is inside the
   * panel; Tab moves on through the page. Either way a modal layer opened
   * over the panel (the image lightbox) gets the keys to itself.
   */
  protected onDocumentKeydown(event: KeyboardEvent): void {
    const panel = this.panel()?.nativeElement;
    if (!this.snippet() || !panel || this.coveredByAnotherLayer(panel)) {
      return;
    }
    if (event.key === 'Escape') {
      if (this.modal() || panel.contains(this.document.activeElement)) {
        this.close();
      }
      return;
    }
    if (this.modal()) {
      trapTabKey(event, panel);
    }
  }

  /**
   * True while another modal dialog is open. The panel only opens from the
   * page it sits on, so any other modal layer is the one on top of it.
   */
  private coveredByAnotherLayer(panel: HTMLElement): boolean {
    return Array.from(this.document.querySelectorAll('[aria-modal="true"]')).some(
      (layer) => layer !== panel,
    );
  }

  /**
   * Open: remembers the control outside the panel that has focus (the chip
   * that opened or re-pointed it) and, as a modal dialog, moves focus to the
   * close button. Closed: hands focus back to that control, or to the page's
   * main region (the skip link's target) when there is none any more (e.g.
   * it went with its conversation), but only while focus is still in the
   * panel or was dropped on the page. Before the panel has been open it
   * never moves focus.
   */
  private followFocus(open: boolean, modal: boolean, closeBtn: HTMLElement | undefined): void {
    const host = this.host.nativeElement;
    if (!open) {
      if (this.shown) {
        this.shown = false;
        const opener = this.opener;
        this.opener = null;
        restoreFocus(opener?.isConnected ? opener : host.closest('main'), host);
      }
      return;
    }
    this.shown = true;
    const active = currentFocus(this.document);
    if (active && !host.contains(active)) {
      this.opener = active;
    }
    if (modal && closeBtn && !host.contains(this.document.activeElement)) {
      closeBtn.focus();
    }
  }

  copyPath(): void {
    const path = this.filePath();
    if (!path) {
      return;
    }
    void navigator.clipboard.writeText(path).then(() => {
      this.copied.set(true);
      setTimeout(() => this.copied.set(false), 2000);
    });
  }

  /** Tile source: the downscaled variant, never the original (96 px tiles). */
  mediaSrc(image: SnippetImage): string {
    return resolveMediaThumbUrl(image.url);
  }

  mediaSrcset(image: SnippetImage): string {
    return mediaThumbSrcset(image.url);
  }

  onImageClick(image: SnippetImage): void {
    const s = this.snippet();
    if (!s) {
      return;
    }
    this.openImage.emit({ image, snippet: s });
  }

  /** Hides the whole card (not just the broken <img>) when a thumbnail 404s. */
  onImgError(event: Event): void {
    const img = event.target as HTMLElement;
    const card = img.closest('.image-card') as HTMLElement | null;
    if (card) {
      card.style.display = 'none';
    }
  }
}
