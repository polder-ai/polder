/**
 * Persistent thread sidebar.
 *
 * Visual reference: Claude.ai's left rail. Light/neutral, ~280px wide.
 * - The product logo at the very top.
 * - "New chat" button below it with a small `+` icon.
 * - Search toggle reveals a client-side substring filter on thread titles.
 * - Each item shows the title (single-line ellipsis) and a subtle relative
 *   time, re-rendered by the shared minute clock so "5 min ago" keeps
 *   moving while the list is idle. Active thread carries a soft accent
 *   highlight.
 * - Inline rename (pencil icon) and inline confirm-delete (trash icon). The
 *   icons show on hover, on the active row and whenever the row holds focus;
 *   otherwise they are only hidden from view, so Tab and Shift+Tab reach
 *   them and screen readers find them in browse mode.
 * - Focus follows the inline edits: into the rename field (text selected) or
 *   onto "No", and back to the row once the edit ends; after a delete it
 *   moves to the neighbouring row.
 * - Empty / loading / error states are all rendered in-place — no overlays.
 *
 * Standalone, OnPush, signal-driven. No external icon library — every glyph
 * is an inline SVG so we keep the bundle lean and the colours theme-aware.
 */

import {
  Component,
  computed,
  afterNextRender,
  afterRenderEffect,
  ElementRef,
  inject,
  Injector,
  signal,
  viewChild,
} from '@angular/core';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import type { Thread } from '@polder-ai/shared-types';

import { LanguageService } from '../../i18n/language.service';
import { ChatService } from '../../services/chat.service';
import { ClockService } from '../../services/clock.service';
import { IncognitoService } from '../../services/incognito.service';
import { ThreadsService } from '../../services/threads.service';
import { BrandLogoComponent } from '../brand-logo.component';

type RowMode = 'idle' | 'rename' | 'confirm-delete';

/** `[data-testid="…"]` selector that survives quotes in thread ids. */
function byTestId(testId: string): string {
  return `[data-testid="${testId.replace(/["\\]/g, '\\$&')}"]`;
}

@Component({
  selector: 'pl-thread-sidebar',
  imports: [BrandLogoComponent, TranslocoPipe],
  template: `
    <!-- Decorative: the page heading in the header names the product once. -->
    <pl-brand-logo class="brand" aria-hidden="true" />

    <div class="actions">
      <button type="button" class="new-chat" data-testid="new-chat-btn" (click)="onNewChat()">
        <span class="icon" aria-hidden="true">
          <svg
            viewBox="0 0 24 24"
            width="14"
            height="14"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <line x1="12" y1="5" x2="12" y2="19" />
            <line x1="5" y1="12" x2="19" y2="12" />
          </svg>
        </span>
        {{ 'shell.sidebar.newChat' | transloco }}
      </button>

      <button
        type="button"
        class="icon-btn search-toggle"
        data-testid="search-toggle"
        [attr.aria-pressed]="searchOpen()"
        [attr.aria-label]="'shell.sidebar.search' | transloco"
        (click)="toggleSearch()"
      >
        <svg
          viewBox="0 0 24 24"
          width="14"
          height="14"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
          stroke-linejoin="round"
        >
          <circle cx="11" cy="11" r="7" />
          <line x1="21" y1="21" x2="16.65" y2="16.65" />
        </svg>
      </button>
    </div>
    <!-- Narrow screens only (#252): the header has no room for the incognito toggle. -->
    @if (incognito.offered()) {
      <button
        type="button"
        class="new-incognito"
        data-testid="new-incognito-btn"
        [disabled]="incognito.starting()"
        (click)="incognito.start()"
      >
        {{ 'shell.incognito.newChat' | transloco }}
      </button>
    }

    @if (searchOpen()) {
      <!-- A plain value binding, like the rename field: no FormsModule (and
           its ~30 kB) on the chat route for one text field. -->
      <input
        #searchInput
        type="text"
        class="pl-input search-input"
        data-testid="search-input"
        [attr.aria-label]="'shell.sidebar.searchLabel' | transloco"
        [attr.placeholder]="'shell.sidebar.searchPlaceholder' | transloco"
        autocomplete="off"
        [value]="searchTerm()"
        (input)="onSearchInput(searchInput.value)"
      />
    }

    @if (threads.loading() && threads.threads().length === 0) {
      <ul class="thread-list skeleton" data-testid="skeleton">
        <li class="skeleton-row"></li>
        <li class="skeleton-row"></li>
        <li class="skeleton-row"></li>
      </ul>
    } @else if (filteredThreads().length === 0) {
      <p class="empty" data-testid="empty">
        @if (searchTerm().trim().length > 0) {
          {{ 'shell.sidebar.noMatches' | transloco: { term: searchTerm() } }}
        } @else {
          {{ 'shell.sidebar.empty' | transloco }}
        }
      </p>
    } @else {
      <ul class="thread-list">
        @for (t of filteredThreads(); track t.id) {
          <li
            class="thread-row"
            [class.active]="t.id === threads.activeThreadId()"
            [attr.data-testid]="'thread-row-' + t.id"
          >
            @if (rowState(t.id).mode === 'rename') {
              <!-- A plain value binding, not ngModel: ngModel writes the
                   value after the render, too late for the select-all
                   that startRename() schedules. -->
              <input
                #renameInput
                type="text"
                class="rename-input"
                [attr.data-testid]="'rename-input-' + t.id"
                [attr.aria-label]="'chat.sidebar.renameLabel' | transloco: { title: t.title }"
                [value]="rowState(t.id).draft"
                (input)="updateDraft(t.id, renameInput.value)"
                (keydown.enter)="commitRename(t)"
                (keydown.escape)="cancelEditing(t.id); $event.stopPropagation()"
                (blur)="commitRename(t)"
              />
            } @else {
              <button type="button" class="thread-main" (click)="onSelect(t)">
                <span class="title" [attr.title]="t.title">{{ t.title }}</span>
                <span class="meta">{{ relativeTime(t.updatedAt, now()) }}</span>
              </button>

              @if (rowState(t.id).mode === 'confirm-delete') {
                <span
                  class="confirm"
                  role="group"
                  [attr.aria-label]="'chat.sidebar.deleteGroup' | transloco: { title: t.title }"
                  [attr.data-testid]="'confirm-' + t.id"
                >
                  <span class="confirm-text">{{ 'chat.sidebar.confirmText' | transloco }}</span>
                  <button
                    type="button"
                    class="confirm-yes"
                    [attr.data-testid]="'confirm-yes-' + t.id"
                    (click)="confirmDelete(t)"
                  >
                    {{ 'chat.sidebar.confirmYes' | transloco }}
                  </button>
                  <button
                    type="button"
                    class="confirm-no"
                    [attr.data-testid]="'confirm-no-' + t.id"
                    (click)="cancelEditing(t.id)"
                  >
                    {{ 'chat.sidebar.confirmNo' | transloco }}
                  </button>
                </span>
              } @else {
                <span class="row-actions">
                  <button
                    type="button"
                    class="icon-btn"
                    [attr.aria-label]="'chat.sidebar.rename' | transloco"
                    [attr.data-testid]="'rename-btn-' + t.id"
                    (click)="startRename(t)"
                  >
                    <svg
                      viewBox="0 0 24 24"
                      width="12"
                      height="12"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                    >
                      <path d="M12 20h9" />
                      <path d="M16.5 3.5a2.121 2.121 0 1 1 3 3L7 19l-4 1 1-4Z" />
                    </svg>
                  </button>
                  <button
                    type="button"
                    class="icon-btn"
                    [attr.aria-label]="'chat.sidebar.delete' | transloco"
                    [attr.data-testid]="'delete-btn-' + t.id"
                    (click)="askDelete(t)"
                  >
                    <svg
                      viewBox="0 0 24 24"
                      width="12"
                      height="12"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                    >
                      <polyline points="3 6 5 6 21 6" />
                      <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6" />
                      <path d="M10 11v6" />
                      <path d="M14 11v6" />
                      <path d="M9 6V4a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v2" />
                    </svg>
                  </button>
                </span>
              }
            }
          </li>
        }
      </ul>
    }
  `,
  styles: [
    `
      :host {
        display: flex;
        flex-direction: column;
        gap: 10px;
        height: 100%;
        padding: 16px 12px;
        box-sizing: border-box;
        background: var(--pl-bg-muted);
        border-right: 1px solid var(--pl-border);
        color: var(--pl-fg);
        overflow: hidden;
      }
      /* The product logo. */
      .brand {
        padding: 0 0 6px;
      }
      .actions {
        display: flex;
        gap: 6px;
        align-items: center;
      }
      .new-chat {
        flex: 1;
        display: inline-flex;
        align-items: center;
        gap: 6px;
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 8px 12px;
        border-radius: var(--pl-radius);
        cursor: pointer;
        font-size: 0.88rem;
        text-align: left;
      }
      .new-chat:hover {
        background: var(--pl-hover);
      }
      /* Shown in the drawer layout only; wider, the header has the toggle. */
      .new-incognito {
        display: none;
        align-items: center;
        background: transparent;
        border: 1px dashed var(--pl-border);
        color: var(--pl-fg);
        padding: 8px 12px;
        border-radius: var(--pl-radius);
        cursor: pointer;
        font-size: 0.88rem;
        text-align: left;
      }
      .new-incognito:hover {
        background: var(--pl-hover);
      }
      @media (max-width: 800px) {
        .new-incognito {
          display: flex;
        }
      }
      .icon {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        color: var(--pl-fg-muted);
      }
      .icon-btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        background: transparent;
        border: 1px solid transparent;
        color: var(--pl-fg-muted);
        width: 28px;
        height: 28px;
        border-radius: 6px;
        cursor: pointer;
      }
      .icon-btn:hover {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      .search-input {
        font-size: 0.85rem;
      }
      .thread-list {
        list-style: none;
        margin: 4px 0 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 2px;
        overflow-y: auto;
        flex: 1;
      }
      .thread-row {
        display: flex;
        align-items: center;
        gap: 4px;
        padding: 4px 4px;
        border-radius: 6px;
        position: relative;
      }
      .thread-row:hover {
        background: var(--pl-hover);
      }
      .thread-row.active {
        background: color-mix(in srgb, var(--pl-accent) 14%, transparent);
      }
      .thread-row.active .title {
        color: var(--pl-fg);
      }
      /* The radius rounds the shared focus ring, like the row it sits in. */
      .thread-main {
        flex: 1;
        min-width: 0;
        background: transparent;
        border: none;
        border-radius: 4px;
        text-align: left;
        cursor: pointer;
        padding: 4px 6px;
        color: inherit;
        display: flex;
        flex-direction: column;
        gap: 2px;
      }
      .title {
        font-size: 0.86rem;
        color: var(--pl-fg);
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
      }
      .meta {
        font-size: 0.72rem;
        color: var(--pl-fg-muted);
      }
      /* The row icons stay in the tab order and the accessibility tree, so
         Shift+Tab and a screen reader's browse mode find them too. While
         the row has neither hover nor focus (and is not the active one)
         they are only hidden from view: clipped to nothing and out of the
         flow, so the title keeps the row's width and a tap cannot hit them.
         Focus on an icon gives its row focus-within, which shows them. */
      .row-actions {
        display: inline-flex;
        gap: 2px;
        position: absolute;
        width: 1px;
        height: 1px;
        margin: -1px;
        overflow: hidden;
        clip: rect(0, 0, 0, 0);
        white-space: nowrap;
      }
      .thread-row:hover .row-actions,
      .thread-row.active .row-actions,
      .thread-row:focus-within .row-actions {
        position: static;
        width: auto;
        height: auto;
        margin: 0;
        overflow: visible;
        clip: auto;
      }
      .rename-input {
        flex: 1;
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 4px 8px;
        border-radius: 6px;
        font-size: 0.86rem;
      }
      .confirm {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        font-size: 0.78rem;
        color: var(--pl-fg-muted);
        /* Brief fade-in to make the confirm prompt feel
           intentional rather than a flicker on hover. */
        animation: pl-confirm-fade-in 200ms ease-out;
      }
      @keyframes pl-confirm-fade-in {
        from {
          opacity: 0;
          transform: translateY(-2px);
        }
        to {
          opacity: 1;
          transform: translateY(0);
        }
      }
      .confirm-text {
        margin-right: 4px;
      }
      .confirm-yes,
      .confirm-no {
        background: transparent;
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 4px 10px;
        border-radius: 4px;
        font-size: 0.78rem;
        cursor: pointer;
      }
      .confirm-yes:hover {
        background: var(--pl-accent);
        color: var(--pl-on-accent);
        border-color: var(--pl-accent);
      }
      .confirm-no:hover {
        background: var(--pl-hover);
      }
      .empty {
        margin: 18px 8px;
        font-size: 0.82rem;
        color: var(--pl-fg-muted);
        text-align: center;
      }
      .skeleton {
        list-style: none;
        margin: 4px 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 6px;
      }
      .skeleton-row {
        height: 32px;
        border-radius: 6px;
        background: linear-gradient(
          90deg,
          var(--pl-hover) 0%,
          var(--pl-bg) 50%,
          var(--pl-hover) 100%
        );
        background-size: 200% 100%;
        animation: pl-shimmer 1.4s ease-in-out infinite;
      }
      @keyframes pl-shimmer {
        0% {
          background-position: 100% 0;
        }
        100% {
          background-position: -100% 0;
        }
      }
    `,
  ],
})
export class ThreadSidebarComponent {
  readonly threads = inject(ThreadsService);
  private readonly chat = inject(ChatService);
  protected readonly incognito = inject(IncognitoService);
  private readonly host: ElementRef<HTMLElement> = inject(ElementRef);
  private readonly injector = inject(Injector);
  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);
  /** Moves once a minute, so the relative times re-render on their own. */
  protected readonly now = inject(ClockService).minuteTick();

  readonly searchOpen = signal<boolean>(false);
  readonly searchTerm = signal<string>('');

  /** Test seam: latches to true when the search field received focus. */
  readonly searchInputFocused = signal<boolean>(false);

  private readonly searchInput = viewChild<ElementRef<HTMLInputElement>>('searchInput');

  /** Per-row UI state — id -> {mode, draft}. Resets on every render of the row. */
  private readonly rowStates = signal<Record<string, { mode: RowMode; draft: string }>>({});

  readonly filteredThreads = computed<Thread[]>(() => {
    const term = this.searchTerm().trim().toLowerCase();
    const list = this.threads.threads();
    if (!term) {
      return list;
    }
    return list.filter((t) => t.title.toLowerCase().includes(term));
  });

  constructor() {
    // Initial load. ThreadsService dedupes implicitly via signals.
    this.threads.loadThreads();

    // Focus the search field once the render that opened it has put it in
    // the DOM (the viewChild signal is set by then).
    afterRenderEffect(() => {
      const input = this.searchOpen() ? this.searchInput() : undefined;
      if (!input) {
        return;
      }
      input.nativeElement.focus();
      this.searchInputFocused.set(true);
    });
  }

  rowState(id: string): { mode: RowMode; draft: string } {
    return this.rowStates()[id] ?? { mode: 'idle', draft: '' };
  }

  toggleSearch(): void {
    const next = !this.searchOpen();
    this.searchOpen.set(next);
    if (!next) {
      this.searchTerm.set('');
    }
  }

  onSearchInput(value: string): void {
    this.searchTerm.set(value);
  }

  onNewChat(): void {
    this.threads.selectThread(null);
    this.chat.clearForNewChat();
  }

  onSelect(t: Thread): void {
    if (this.threads.activeThreadId() === t.id) {
      return;
    }
    this.threads.selectThread(t.id);
  }

  startRename(t: Thread): void {
    this.setRow(t.id, { mode: 'rename', draft: t.title });
    // Typing replaces the old title, like a file rename.
    this.focusAfterRender((host) => host.querySelector(byTestId('rename-input-' + t.id)), {
      select: true,
    });
  }

  updateDraft(id: string, value: string): void {
    const cur = this.rowState(id);
    this.setRow(id, { ...cur, draft: value });
  }

  commitRename(t: Thread): void {
    const state = this.rowState(t.id);
    if (state.mode !== 'rename') {
      return;
    }
    const next = state.draft.trim();
    this.clearRow(t.id);
    // Enter removes the focused field: land on the row (renamed rows move to
    // the top). A commit by clicking elsewhere keeps that click's focus.
    this.focusAfterRender((host) => this.rowButton(host, t.id), { onlyIfLost: true });
    if (!next || next === t.title) {
      return;
    }
    this.threads.renameThread(t.id, next).subscribe({
      error: () => {
        // Optimistic rollback handled by ThreadsService; nothing to do here.
      },
    });
  }

  askDelete(t: Thread): void {
    this.setRow(t.id, { mode: 'confirm-delete', draft: '' });
    // The safe answer gets focus; the group label names the thread.
    this.focusAfterRender((host) => host.querySelector(byTestId('confirm-no-' + t.id)));
  }

  confirmDelete(t: Thread): void {
    const index = this.filteredThreads().findIndex((x) => x.id === t.id);
    this.clearRow(t.id);
    const wasActive = this.threads.activeThreadId() === t.id;
    this.threads.deleteThread(t.id).subscribe({
      next: () => {
        if (wasActive) {
          this.chat.clearForNewChat();
        }
      },
      error: () => {
        /* rolled back upstream */
      },
    });
    // The row is gone (optimistic delete): continue on the row that took its
    // place, else the one above, else "New chat".
    this.focusAfterRender(
      (host) => {
        const rows = host.querySelectorAll<HTMLElement>('.thread-main');
        return rows[index] ?? rows[index - 1] ?? host.querySelector(byTestId('new-chat-btn'));
      },
      { onlyIfLost: true },
    );
  }

  cancelEditing(id: string): void {
    this.clearRow(id);
    this.focusAfterRender((host) => this.rowButton(host, id), { onlyIfLost: true });
  }

  /**
   * Format `updatedAt` (epoch millis) as a relative-time label in the
   * active language, relative to `now` (the template passes the minute
   * clock). Coarse buckets, no library — matches the visual reference.
   */
  relativeTime(updatedAt: number, now: number = Date.now()): string {
    // Read the language so the labels follow a language switch.
    this.language.lang();
    const t = (key: string, count?: number): string =>
      this.i18n.translate(`chat.sidebar.time.${key}`, count === undefined ? {} : { count });
    const diff = now - updatedAt;
    if (diff < 0 || diff < 60_000) {
      return t('now');
    }
    const minutes = Math.floor(diff / 60_000);
    if (minutes < 60) {
      return t('minutes', minutes);
    }
    const hours = Math.floor(minutes / 60);
    if (hours < 24) {
      return hours === 1 ? t('oneHour') : t('hours', hours);
    }
    const days = Math.floor(hours / 24);
    if (days === 1) {
      return t('yesterday');
    }
    if (days < 7) {
      return t('days', days);
    }
    if (days < 30) {
      const weeks = Math.floor(days / 7);
      return weeks === 1 ? t('oneWeek') : t('weeks', weeks);
    }
    const months = Math.floor(days / 30);
    return months === 1 ? t('oneMonth') : t('months', months);
  }

  /**
   * Moves focus once the next render has swapped a row's controls (the
   * control that had focus is gone by then). With `onlyIfLost`, focus stays
   * wherever the user already put it.
   */
  private focusAfterRender(
    find: (host: HTMLElement) => HTMLElement | null | undefined,
    { onlyIfLost = false, select = false } = {},
  ): void {
    afterNextRender(
      () => {
        const host = this.host.nativeElement;
        const active = host.ownerDocument.activeElement;
        if (onlyIfLost && active && active !== host.ownerDocument.body) {
          return;
        }
        const target = find(host);
        target?.focus();
        if (select && target instanceof HTMLInputElement) {
          target.select();
        }
      },
      { injector: this.injector },
    );
  }

  /** The row's main (select) button; always visible, unlike the row icons. */
  private rowButton(host: HTMLElement, id: string): HTMLElement | null {
    return host.querySelector<HTMLElement>(`${byTestId('thread-row-' + id)} .thread-main`);
  }

  private setRow(id: string, value: { mode: RowMode; draft: string }): void {
    this.rowStates.update((s) => ({ ...s, [id]: value }));
  }

  private clearRow(id: string): void {
    this.rowStates.update((s) => {
      if (!s[id]) {
        return s;
      }
      const next = { ...s };
      delete next[id];
      return next;
    });
  }
}
