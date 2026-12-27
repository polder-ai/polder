/**
 * Collapsible "Sources (N)" footer rendered under an assistant answer.
 *
 * Groups the message's snippets per source document (a bap.pdf cited via
 * three chunks is one entry) and shows, per entry: a source-type badge, the
 * title, a detail line (Jira issue key, Confluence page, file path), the
 * inline chip numbers that cite it, and the per-source actions:
 *
 * - "Open" — plain anchor to Snippet.url in a NEW tab (target="_blank"), so
 *   the chat session stays put. For filesystem sources this is a file:// URI;
 *   whether the browser honours it depends on local policy
 *   (IntranetFileLinksEnabled) — the copy-path button is the fallback.
 * - "Copy path" — filesystem only, copies metadata.path to the clipboard.
 *
 * Clicking the row itself emits `openSnippet` so the parent can show the
 * snippet text in the citation side panel.
 *
 * When any of the group's snippets carry `images`, a small thumbnail row is
 * rendered under the row — deduped by image id across the group's snippets,
 * capped at 4 visible tiles plus a "+N" overflow chip. Clicking a thumbnail
 * emits `openImage` so the parent can drive the shared image lightbox.
 */

import { Component, computed, inject, input, output, signal } from '@angular/core';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import type { Snippet, SnippetImage } from '@polder-ai/shared-types';

import { LanguageService } from '../i18n/language.service';
import {
  AGENT_REGISTRY,
  CURRENT_ACCESS,
  sourceGranted,
  sourceNameText,
} from '../services/access.util';
import type { SnippetImageRef } from './image-lightbox.component';
import {
  filesystemHref,
  isOwnDocument,
  mediaThumbSrcset,
  resolveMediaThumbUrl,
} from './source-link.util';

/** Max thumbnail tiles rendered before collapsing the rest into "+N". */
const MAX_VISIBLE_THUMBS = 4;

interface SourceEntry {
  key: string;
  snippet: Snippet;
  /** Inline chip numbers (1-based) that cite any chunk of this document. */
  numbers: number[];
  /** Number of snippets/chunks grouped into this entry. */
  chunkCount: number;
  /** Images from all of the group's snippets, deduped by image id. */
  images: SnippetImageRef[];
  /** Detail line under the title (issue key, file path); '' = none. */
  detail: string;
  /** Href of the "Open" action; '' = no link. */
  href: string;
  /** The first MAX_VISIBLE_THUMBS images, rendered as tiles. */
  visibleImages: SnippetImageRef[];
  /** Images beyond those, summed up in the "+N" chip. */
  hiddenImageCount: number;
}

/** Translation key of the badge text per source type. */
const SOURCE_LABEL_KEY: Record<string, string> = {
  confluence: 'common.sources.confluence',
  jira: 'common.sources.jira',
  filesystem: 'chat.sources.type.filesystem',
  project: 'chat.sources.type.project',
  conversation: 'chat.sources.type.conversation',
  incognito: 'chat.sources.type.incognito',
};

@Component({
  selector: 'pl-sources-list',
  imports: [TranslocoPipe],
  template: `
    @if (entries().length > 0) {
      <section class="sources" data-testid="sources-list">
        <button
          type="button"
          class="sources-toggle"
          [attr.aria-expanded]="open()"
          (click)="open.set(!open())"
        >
          <span class="chevron" [class.rotated]="open()" aria-hidden="true">▸</span>
          {{ 'chat.sources.toggle' | transloco: { count: entries().length } }}
        </button>
        @if (open()) {
          <ul class="source-rows" [attr.aria-label]="'chat.sources.list' | transloco">
            @for (entry of entries(); track entry.key) {
              <li>
                <div
                  class="source-row"
                  role="button"
                  tabindex="0"
                  (click)="openSnippet.emit(entry.snippet)"
                  (keydown.enter)="onRowKeydown($event, entry.snippet)"
                  (keydown.space)="onRowKeydown($event, entry.snippet)"
                >
                  <span class="source-badge" [attr.data-source]="entry.snippet.source">
                    {{ label(entry.snippet) }}
                  </span>
                  <span class="source-main">
                    <span class="source-title">{{ entry.snippet.title }}</span>
                    @if (entry.detail) {
                      <span class="source-detail" [title]="entry.detail">
                        {{ entry.detail }}
                      </span>
                    }
                  </span>
                  @if (entry.numbers.length > 0) {
                    <span
                      class="cite-numbers"
                      [attr.aria-label]="'chat.sources.citedAs' | transloco"
                    >
                      @for (n of entry.numbers; track n) {
                        <span class="cite-number">{{ n }}</span>
                      }
                    </span>
                  }
                  <span class="source-actions">
                    @if (entry.snippet.source === 'filesystem' && path(entry.snippet)) {
                      <button
                        type="button"
                        class="action-btn"
                        (click)="copyPath(entry.snippet, entry.key, $event)"
                      >
                        {{
                          (copiedKey() === entry.key
                            ? 'chat.sources.copied'
                            : 'chat.sources.copyPath'
                          ) | transloco
                        }}
                      </button>
                    }
                    @if (entry.href) {
                      <a
                        class="action-link"
                        [href]="entry.href"
                        target="_blank"
                        rel="noopener noreferrer"
                        (click)="onOpenClick($event)"
                      >
                        {{ 'chat.sources.open' | transloco }}
                      </a>
                    }
                  </span>
                </div>
                @if (entry.images.length > 0) {
                  <div class="thumb-row" [attr.aria-label]="'chat.sources.images' | transloco">
                    @for (ref of entry.visibleImages; track ref.image.id) {
                      @if (mediaGranted(ref.snippet.source)) {
                        <button
                          type="button"
                          class="thumb"
                          [attr.aria-label]="
                            'chat.image.open' | transloco: { name: ref.image.fileName || '' }
                          "
                          (click)="onThumbClick(ref, $event)"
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
                        <span class="thumb thumb-unavailable" data-testid="image-unavailable">
                          {{ 'chat.image.unavailable' | transloco }}
                        </span>
                      }
                    }
                    @if (entry.hiddenImageCount > 0) {
                      <span
                        class="thumb-overflow"
                        [attr.aria-label]="
                          'chat.sources.moreImages' | transloco: { count: entry.hiddenImageCount }
                        "
                      >
                        +{{ entry.hiddenImageCount }}
                      </span>
                    }
                  </div>
                }
              </li>
            }
          </ul>
        }
      </section>
    }
  `,
  styles: [
    `
      .sources {
        margin-top: 14px;
        padding-top: 10px;
        border-top: 1px solid var(--pl-border);
      }
      .sources-toggle {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        background: transparent;
        border: none;
        color: var(--pl-fg-muted);
        font: inherit;
        font-size: 0.85rem;
        font-weight: 600;
        cursor: pointer;
        padding: 2px 4px;
        border-radius: 6px;
      }
      .sources-toggle:hover,
      .sources-toggle:focus-visible {
        background: var(--pl-hover);
      }
      .chevron {
        display: inline-block;
        transition: transform 120ms ease;
        font-size: 0.8rem;
      }
      .chevron.rotated {
        transform: rotate(90deg);
      }
      .source-rows {
        list-style: none;
        margin: 8px 0 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 6px;
      }
      .source-row {
        display: flex;
        align-items: center;
        gap: 10px;
        padding: 8px 10px;
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        background: var(--pl-bg-muted);
        cursor: pointer;
        font-size: 0.85rem;
      }
      .source-row:hover,
      .source-row:focus-visible {
        background: var(--pl-hover);
      }
      .source-badge {
        flex: none;
        padding: 2px 8px;
        border-radius: 999px;
        border: 1px solid var(--pl-border);
        background: var(--pl-bg);
        color: var(--pl-fg-muted);
        font-size: 0.72rem;
        font-weight: 600;
        letter-spacing: 0.02em;
      }
      .source-main {
        flex: 1;
        min-width: 0;
        display: flex;
        flex-direction: column;
        gap: 2px;
      }
      .source-title {
        color: var(--pl-fg);
        font-weight: 500;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }
      .source-detail {
        color: var(--pl-fg-muted);
        font-size: 0.78rem;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        font-family: var(--pl-font-mono);
      }
      .cite-numbers {
        flex: none;
        display: inline-flex;
        gap: 4px;
      }
      .cite-number {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-width: 18px;
        height: 18px;
        padding: 0 4px;
        border: 1px solid var(--pl-border);
        background: var(--pl-bg);
        color: var(--pl-accent);
        border-radius: 5px;
        font-size: 0.7rem;
        font-weight: 600;
      }
      .source-actions {
        flex: none;
        display: inline-flex;
        align-items: center;
        gap: 8px;
      }
      /* Underlined by the global link style (WCAG 1.4.1). */
      .action-link {
        color: var(--pl-accent);
        font-size: 0.82rem;
      }
      .action-btn {
        background: transparent;
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 2px 8px;
        border-radius: 6px;
        cursor: pointer;
        font-size: 0.76rem;
      }
      .action-btn:hover {
        background: var(--pl-hover);
      }
      /* No room on a phone for the title between the badge and the actions: it
         gets a line of its own. */
      @media (max-width: 480px) {
        .source-row {
          flex-wrap: wrap;
          gap: 6px 10px;
        }
        .source-main {
          flex: 1 0 100%;
          order: 1;
        }
        .source-actions {
          margin-left: auto;
        }
      }
      .thumb-row {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
        margin-top: 6px;
        padding: 0 10px;
      }
      .thumb {
        flex: none;
        width: 72px;
        height: 56px;
        padding: 0;
        border: 1px solid var(--pl-border);
        border-radius: 6px;
        background: var(--pl-bg-muted);
        cursor: pointer;
        overflow: hidden;
      }
      .thumb:hover,
      .thumb:focus-visible {
        border-color: var(--pl-accent);
      }
      .thumb img {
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
      .thumb-overflow {
        flex: none;
        width: 72px;
        height: 56px;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        border: 1px solid var(--pl-border);
        border-radius: 6px;
        background: var(--pl-bg-muted);
        color: var(--pl-fg-muted);
        font-size: 0.78rem;
        font-weight: 600;
      }
    `,
  ],
})
export class SourcesListComponent {
  readonly snippets = input.required<Snippet[]>();
  /** Snippet.id -> inline chip number, as derived by MessageComponent. */
  readonly numbering = input<ReadonlyMap<string, number>>(new Map());
  readonly openSnippet = output<Snippet>();
  readonly openImage = output<SnippetImageRef>();

  readonly open = signal(false);
  readonly copiedKey = signal<string | null>(null);

  private readonly access = inject(CURRENT_ACCESS);
  private readonly agents = inject(AGENT_REGISTRY);
  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);

  /**
   * One entry per source document. Cited documents first (by lowest chip
   * number), then uncited retrieval context by score. Everything a row
   * renders is derived here, once per input change, so change detection
   * only reads fields.
   */
  readonly entries = computed<SourceEntry[]>(() => {
    const numbering = this.numbering();
    const groups = new Map<string, SourceEntry>();
    for (const s of this.snippets()) {
      const key = this.groupKey(s);
      const n = numbering.get(s.id);
      const existing = groups.get(key);
      if (existing) {
        existing.chunkCount += 1;
        if (n !== undefined) {
          existing.numbers.push(n);
        }
        this.mergeImages(existing.images, s);
      } else {
        const entry: SourceEntry = {
          key,
          snippet: s,
          numbers: n !== undefined ? [n] : [],
          chunkCount: 1,
          images: [],
          detail: this.detail(s),
          href: this.openHref(s),
          visibleImages: [],
          hiddenImageCount: 0,
        };
        this.mergeImages(entry.images, s);
        groups.set(key, entry);
      }
    }
    const entries = [...groups.values()];
    for (const e of entries) {
      e.numbers.sort((a, b) => a - b);
      e.visibleImages = e.images.slice(0, MAX_VISIBLE_THUMBS);
      e.hiddenImageCount = e.images.length - e.visibleImages.length;
    }
    entries.sort((a, b) => {
      if (a.numbers.length > 0 && b.numbers.length > 0) {
        return a.numbers[0] - b.numbers[0];
      }
      if (a.numbers.length > 0) return -1;
      if (b.numbers.length > 0) return 1;
      return b.snippet.score - a.snippet.score;
    });
    return entries;
  });

  label(s: Snippet): string {
    // Read the language so the badge follows a language switch.
    this.language.lang();
    const key = Object.hasOwn(SOURCE_LABEL_KEY, s.source) ? SOURCE_LABEL_KEY[s.source] : undefined;
    // Any other agent (ADR 0025): its display name from the registry.
    return key
      ? this.i18n.translate(key)
      : sourceNameText((k) => this.i18n.translate(k), s.source, this.agents());
  }

  /** Secondary line per source type: issue key, file path, or none. */
  detail(s: Snippet): string {
    switch (s.source) {
      case 'jira':
        return (s.metadata?.['issue_key'] as string) ?? '';
      case 'filesystem':
        return this.path(s);
      default:
        return '';
    }
  }

  path(s: Snippet): string {
    return (s.metadata?.['path'] as string) ?? '';
  }

  /**
   * Href for the "Open" action. Filesystem sources link the bare drive-path
   * form (X:/share/…) instead of file:/// (see filesystemHref).
   */
  openHref(s: Snippet): string {
    if (isOwnDocument(s)) {
      // No link to the original in beta.1; never an empty or local href.
      return '';
    }
    if (s.source === 'filesystem') {
      return filesystemHref(this.path(s), s.url);
    }
    return s.url;
  }

  /**
   * Keyboard activation of the row itself. Guarded on `currentTarget` so an
   * Enter/Space on the inner "Open"/"Copy path" controls (whose keydown
   * bubbles up) does not ALSO open the panel.
   */
  onRowKeydown(event: Event, s: Snippet): void {
    if (event.target !== event.currentTarget) {
      return;
    }
    event.preventDefault();
    this.openSnippet.emit(s);
  }

  /** The "Open" link: keeps the row from also opening the panel. */
  onOpenClick(event: Event): void {
    event.stopPropagation();
  }

  copyPath(s: Snippet, key: string, event: Event): void {
    event.stopPropagation();
    const path = this.path(s);
    if (!path) {
      return;
    }
    void navigator.clipboard.writeText(path).then(() => {
      this.copiedKey.set(key);
      setTimeout(() => this.copiedKey.set(null), 2000);
    });
  }

  /**
   * What makes two snippets the same document: its link or path, else its
   * title. A project document (also a file of this chat) has neither link nor
   * path, and two documents may share a name: its id (metadata.documentId, or
   * metadata.uploadId for an incognito file) tells them apart.
   */
  private groupKey(s: Snippet): string {
    if (isOwnDocument(s)) {
      return `${s.source}|${s.metadata?.['documentId'] ?? s.metadata?.['uploadId'] ?? s.title}`;
    }
    return `${s.source}|${s.url || this.path(s) || s.title}`;
  }

  /**
   * Appends `s.images` into `target`, deduped by image id (first snippet wins ownership).
   * Project documents (and the files of this chat) show no images in beta.1.
   */
  private mergeImages(target: SnippetImageRef[], s: Snippet): void {
    if (isOwnDocument(s)) {
      return;
    }
    for (const image of s.images ?? []) {
      if (!target.some((r) => r.image.id === image.id)) {
        target.push({ image, snippet: s });
      }
    }
  }

  /** Tile source: the downscaled variant, never the original (96 px tiles). */
  mediaSrc(image: SnippetImage): string {
    return resolveMediaThumbUrl(image.url);
  }

  mediaSrcset(image: SnippetImage): string {
    return mediaThumbSrcset(image.url);
  }

  /** False for an image whose source the user's role does not grant (roles on). */
  mediaGranted(source: Snippet['source']): boolean {
    return sourceGranted(this.access(), source);
  }

  onThumbClick(ref: SnippetImageRef, event: Event): void {
    event.stopPropagation();
    this.openImage.emit(ref);
  }

  /** Hides the whole tile (not just the broken <img>) when a thumbnail 404s. */
  onImgError(event: Event): void {
    const img = event.target as HTMLElement;
    const tile = img.closest('.thumb') as HTMLElement | null;
    if (tile) {
      tile.style.display = 'none';
    }
  }
}
