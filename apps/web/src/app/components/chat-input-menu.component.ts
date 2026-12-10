/**
 * Menu button of the chat composer: a "+" that opens a short menu of actions.
 *
 * Generic on purpose: the composer hands it a list of items and gets the id
 * of the picked one back, so a later feature only adds an item. An item can be
 * `disabled`: it is announced as unavailable and picking it does nothing.
 *
 * Hand-built WAI-ARIA menu button:
 *   - The trigger (`aria-haspopup="menu"`, `aria-expanded`, `aria-controls`)
 *     opens on click (which Enter and Space also produce on a native button),
 *     ArrowDown (first item) and ArrowUp (last item). Clicking it again
 *     closes the menu.
 *   - In the menu ArrowUp/ArrowDown move (and wrap), Home/End jump, Escape
 *     closes and returns focus to the trigger, Tab closes and moves on.
 *     Focus leaving the component, or a pointer press outside it, closes it.
 *   - Picking an item closes the menu, focuses the trigger and then emits
 *     `itemPick`, all synchronously: some mobile browsers only open a file
 *     picker from inside the user gesture, so nothing may be deferred.
 *   - The panel stays in the DOM and is toggled with `hidden`, so an item is
 *     always queryable; focusing an item waits for the render that shows it.
 */

import {
  Component,
  ElementRef,
  afterRenderEffect,
  effect,
  inject,
  input,
  output,
  signal,
  untracked,
  viewChild,
  viewChildren,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';

/** One entry of the composer menu. */
export interface ChatInputMenuItem {
  id: string;
  /** Transloco key of the visible label. */
  labelKey: string;
  /** Parameters of the label. */
  labelParams?: Readonly<Record<string, string>>;
  /** Transloco key of a short line under the label, saying what the item does. */
  hintKey?: string;
  icon: 'document' | 'project' | 'shared' | 'calculate';
  /**
   * Shown but not usable (`aria-disabled`, so it stays reachable and readable):
   * picking it does nothing, and the label says what is missing.
   */
  disabled?: boolean;
  testId?: string;
}

type PendingFocus = 'first' | 'last';

let nextInstance = 0;

@Component({
  selector: 'pl-chat-input-menu',
  imports: [TranslocoPipe],
  host: {
    '(document:pointerdown)': 'onDocumentPointerDown($event)',
    '(focusout)': 'onFocusOut($event)',
  },
  template: `
    <button
      #trigger
      type="button"
      class="menu-trigger"
      data-testid="composer-more"
      aria-haspopup="menu"
      [id]="triggerId"
      [attr.aria-expanded]="open()"
      [attr.aria-controls]="menuId"
      [attr.aria-label]="'chat.input.more' | transloco"
      [attr.title]="'chat.input.more' | transloco"
      [disabled]="disabled()"
      (click)="onTriggerClick()"
      (keydown)="onTriggerKeydown($event)"
    >
      <svg
        xmlns="http://www.w3.org/2000/svg"
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        stroke-width="2"
        stroke-linecap="round"
        stroke-linejoin="round"
        width="20"
        height="20"
        aria-hidden="true"
      >
        <path d="M12 5v14M5 12h14" />
      </svg>
    </button>
    <div
      class="menu-panel"
      role="menu"
      data-testid="composer-menu"
      [id]="menuId"
      [attr.aria-labelledby]="triggerId"
      [hidden]="!open()"
      (keydown)="onMenuKeydown($event)"
    >
      @for (item of items(); track item.id) {
        <button
          #menuItem
          type="button"
          role="menuitem"
          tabindex="-1"
          class="menu-item"
          [attr.data-testid]="item.testId ?? null"
          [attr.aria-disabled]="item.disabled ? 'true' : null"
          [class.menu-item-disabled]="item.disabled"
          (click)="onItemClick(item)"
        >
          @switch (item.icon) {
            @case ('document') {
              <svg
                xmlns="http://www.w3.org/2000/svg"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.8"
                stroke-linecap="round"
                stroke-linejoin="round"
                width="18"
                height="18"
                aria-hidden="true"
              >
                <path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" />
                <path d="M14 3v5h5M9 13h6M9 17h6" />
              </svg>
            }
            @case ('project') {
              <svg
                xmlns="http://www.w3.org/2000/svg"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.8"
                stroke-linecap="round"
                stroke-linejoin="round"
                width="18"
                height="18"
                aria-hidden="true"
              >
                <path
                  d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"
                />
                <path d="M12 11v5M9.5 13.5h5" />
              </svg>
            }
            @case ('shared') {
              <svg
                xmlns="http://www.w3.org/2000/svg"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.8"
                stroke-linecap="round"
                stroke-linejoin="round"
                width="18"
                height="18"
                aria-hidden="true"
              >
                <path
                  d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"
                />
                <circle cx="9.5" cy="12.5" r="1.5" />
                <circle cx="14.5" cy="12.5" r="1.5" />
                <path
                  d="M7 17c.6-1.2 1.6-2 2.5-2s1.9.8 2.5 2M12 17c.6-1.2 1.6-2 2.5-2s1.9.8 2.5 2"
                />
              </svg>
            }
            @case ('calculate') {
              <svg
                xmlns="http://www.w3.org/2000/svg"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="1.8"
                stroke-linecap="round"
                stroke-linejoin="round"
                width="18"
                height="18"
                aria-hidden="true"
              >
                <rect x="5" y="3" width="14" height="18" rx="2" />
                <path d="M8 7h8M8 12h.01M12 12h.01M16 12h.01M8 16h.01M12 16h.01M16 16h.01" />
              </svg>
            }
          }
          @if (item.hintKey) {
            <span class="menu-item-text">
              <span>{{ item.labelKey | transloco: item.labelParams ?? {} }}</span>
              <span class="menu-item-hint">{{ item.hintKey | transloco }}</span>
            </span>
          } @else {
            <span>{{ item.labelKey | transloco: item.labelParams ?? {} }}</span>
          }
        </button>
      }
    </div>
  `,
  styles: [
    `
      :host {
        position: relative;
        display: inline-flex;
      }
      .menu-trigger {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        width: 32px;
        height: 32px;
        padding: 0;
        border: none;
        border-radius: 50%;
        background: transparent;
        color: var(--pl-fg-muted);
        cursor: pointer;
      }
      .menu-trigger:hover:not(:disabled),
      .menu-trigger:focus-visible:not(:disabled),
      .menu-trigger[aria-expanded='true'] {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      .menu-trigger:disabled {
        opacity: 0.5;
        cursor: not-allowed;
      }
      .menu-panel {
        position: absolute;
        bottom: calc(100% + 4px);
        left: 0;
        z-index: 20;
        display: flex;
        flex-direction: column;
        min-width: 200px;
        width: max-content;
        max-width: min(340px, calc(100vw - 32px));
        padding: 4px;
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        border-radius: 12px;
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.14);
      }
      .menu-panel[hidden] {
        display: none;
      }
      .menu-item {
        display: flex;
        align-items: center;
        gap: 10px;
        width: 100%;
        padding: 8px 12px;
        border: none;
        border-radius: 8px;
        background: transparent;
        color: var(--pl-fg);
        font: inherit;
        font-size: 0.92rem;
        text-align: left;
        cursor: pointer;
      }
      .menu-item:hover,
      .menu-item:focus-visible {
        background: var(--pl-hover);
      }
      .menu-item-disabled {
        color: var(--pl-fg-muted);
        cursor: default;
      }
      .menu-item-text {
        display: flex;
        flex-direction: column;
        gap: 2px;
      }
      .menu-item-hint {
        color: var(--pl-fg-muted);
        font-size: 0.8rem;
      }
      @media (pointer: coarse) {
        .menu-trigger {
          width: 44px;
          height: 44px;
        }
        .menu-item {
          min-height: 44px;
        }
      }
    `,
  ],
})
export class ChatInputMenuComponent {
  readonly items = input.required<readonly ChatInputMenuItem[]>();
  readonly disabled = input<boolean>(false);
  /** The id of the picked item. */
  readonly itemPick = output<string>();

  protected readonly open = signal<boolean>(false);
  protected readonly triggerId: string;
  protected readonly menuId: string;

  /** Item to focus once the render that shows the menu has run. */
  private readonly pendingFocus = signal<PendingFocus | null>(null);
  private readonly host: ElementRef<HTMLElement> = inject(ElementRef);
  private readonly trigger = viewChild.required<ElementRef<HTMLButtonElement>>('trigger');
  private readonly menuItems = viewChildren<ElementRef<HTMLButtonElement>>('menuItem');

  constructor() {
    const instance = nextInstance++;
    this.triggerId = `pl-chat-menu-trigger-${instance}`;
    this.menuId = `pl-chat-menu-${instance}`;

    // A disabled composer takes the open menu away.
    effect(() => {
      if (this.disabled()) {
        this.open.set(false);
      }
    });
    // Hidden elements cannot take focus: wait for the render that shows them.
    afterRenderEffect(() => {
      const target = this.pendingFocus();
      if (target === null) {
        return;
      }
      untracked(() => {
        const items = this.menuItems();
        const el = target === 'first' ? items[0] : items[items.length - 1];
        el?.nativeElement.focus();
        this.pendingFocus.set(null);
      });
    });
  }

  protected onTriggerClick(): void {
    if (this.open()) {
      this.open.set(false);
    } else {
      this.openMenu('first');
    }
  }

  protected onTriggerKeydown(event: KeyboardEvent): void {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      this.openMenu('first');
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      this.openMenu('last');
    } else if (event.key === 'Escape' && this.open()) {
      event.preventDefault();
      this.open.set(false);
    }
  }

  protected onMenuKeydown(event: KeyboardEvent): void {
    const items = this.menuItems().map((ref) => ref.nativeElement);
    const current = items.findIndex(
      (el) => el === this.host.nativeElement.ownerDocument.activeElement,
    );
    switch (event.key) {
      case 'ArrowDown':
        event.preventDefault();
        items[(current + 1) % items.length]?.focus();
        break;
      case 'ArrowUp':
        event.preventDefault();
        items[current <= 0 ? items.length - 1 : current - 1]?.focus();
        break;
      case 'Home':
        event.preventDefault();
        items[0]?.focus();
        break;
      case 'End':
        event.preventDefault();
        items[items.length - 1]?.focus();
        break;
      case 'Escape':
        event.preventDefault();
        this.closeToTrigger();
        break;
      case 'Tab':
        // No preventDefault: focus moves on as usual, the menu just closes.
        this.open.set(false);
        break;
    }
  }

  protected onItemClick(item: ChatInputMenuItem): void {
    if (item.disabled) {
      // Stays open: the label says what is missing, and nothing was picked.
      return;
    }
    this.closeToTrigger();
    // Synchronously, inside the click: see the file comment.
    this.itemPick.emit(item.id);
  }

  protected onDocumentPointerDown(event: Event): void {
    if (this.open() && !this.host.nativeElement.contains(event.target as Node | null)) {
      this.open.set(false);
    }
  }

  protected onFocusOut(event: FocusEvent): void {
    const next = event.relatedTarget as Node | null;
    if (this.open() && next && !this.host.nativeElement.contains(next)) {
      this.open.set(false);
    }
  }

  private openMenu(focus: PendingFocus): void {
    if (this.disabled() || this.items().length === 0) {
      return;
    }
    this.open.set(true);
    this.pendingFocus.set(focus);
  }

  private closeToTrigger(): void {
    this.open.set(false);
    this.trigger().nativeElement.focus();
  }
}
