/**
 * The menu of the chat box for `@` (sources) and `/` (actions): a listbox above the box (#480).
 *
 * Focus stays in the text field. The field points at the list (`aria-controls`) and at the
 * active option (`aria-activedescendant`), and CommandBarComponent moves that option with the
 * arrow keys. A command that cannot be used now is shown with the reason and is
 * `aria-disabled`: it can be read, and choosing it does nothing.
 *
 * Pressing the pointer on an option must not take the focus from the text field, or the menu
 * would close (and a phone would fold its keyboard away) before the click arrives.
 */

import { Component, ElementRef, afterRenderEffect, inject, input, output } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { CommandInfo, CommandKind } from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import type { I18nText } from '../../i18n/i18n-text';
import { LanguageService } from '../../i18n/language.service';
import { typedName } from '../../services/command-prefix.util';

/** A command with why it cannot be used now (`block`), or what to know before using it. */
export interface CommandOption {
  command: CommandInfo;
  block: I18nText | null;
  warning: I18nText | null;
}

/** The id of an option's element; the text field's `aria-activedescendant`. */
export function optionId(listId: string, command: CommandInfo): string {
  return `${listId}-${command.id}`;
}

@Component({
  selector: 'pl-command-menu',
  imports: [TranslocoPipe, I18nTextPipe],
  host: { '(pointerdown)': '$event.preventDefault()', '(mousedown)': '$event.preventDefault()' },
  template: `
    <p class="heading" aria-hidden="true">
      {{ (kind() === 'source' ? 'chat.commands.sources' : 'chat.commands.actions') | transloco }}
    </p>
    @if (options().length > 0) {
      <ul
        class="options"
        role="listbox"
        data-testid="command-menu"
        [id]="listId()"
        [attr.aria-label]="
          (kind() === 'source' ? 'chat.commands.sources' : 'chat.commands.actions') | transloco
        "
      >
        @for (option of options(); track option.command.id) {
          <li
            class="option"
            role="option"
            [id]="idOf(option)"
            [attr.data-command]="option.command.id"
            [attr.aria-selected]="option.command.id === active()"
            [attr.aria-disabled]="option.block ? 'true' : null"
            [class.option-active]="option.command.id === active()"
            [class.option-blocked]="option.block"
            (click)="choose.emit(option)"
          >
            <span class="name">{{ nameOf(option) }}</span>
            <span class="description">{{ option.command.description[lang()] }}</span>
            @if (option.block ?? option.warning; as note) {
              <span class="note">{{ note | plText }}</span>
            }
          </li>
        }
      </ul>
    } @else {
      <p class="empty" data-testid="command-menu-empty">{{ emptyText() | plText }}</p>
    }
  `,
  styles: [
    `
      :host {
        position: absolute;
        bottom: calc(100% + 8px);
        left: 0;
        z-index: 20;
        display: flex;
        flex-direction: column;
        box-sizing: border-box;
        width: min(480px, 100%);
        max-height: min(360px, 50dvh);
        padding: 4px;
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        border-radius: 12px;
        box-shadow: 0 8px 24px rgba(0, 0, 0, 0.14);
      }
      .heading {
        flex: none;
        margin: 0;
        padding: 6px 10px 4px;
        color: var(--pl-fg-muted);
        font-size: 0.78rem;
        font-weight: 600;
      }
      .options {
        margin: 0;
        padding: 0;
        overflow-y: auto;
        list-style: none;
      }
      .option {
        display: grid;
        grid-template-columns: minmax(7.5rem, max-content) 1fr;
        column-gap: 12px;
        padding: 8px 10px;
        border-radius: 8px;
        cursor: pointer;
        line-height: 1.4;
        /* Room above and below the active option while the list scrolls. */
        scroll-margin: 4px;
      }
      .option:hover {
        background: var(--pl-bg-muted);
      }
      .option-active,
      .option-active:hover {
        background: var(--pl-hover);
        box-shadow: inset 3px 0 0 var(--pl-accent);
      }
      .option-blocked {
        cursor: default;
      }
      .name {
        color: var(--pl-fg);
        font-size: 0.9rem;
        font-weight: 600;
        overflow-wrap: anywhere;
      }
      .option-blocked .name {
        color: var(--pl-fg-muted);
        font-weight: 500;
      }
      .description,
      .note {
        grid-column: 2;
        color: var(--pl-fg-muted);
        font-size: 0.82rem;
      }
      .note {
        color: var(--pl-accent-special-text);
      }
      .empty {
        margin: 0;
        padding: 4px 10px 8px;
        color: var(--pl-fg-muted);
        font-size: 0.85rem;
        overflow-wrap: anywhere;
      }
      /* A phone has no room for two columns: the name goes above its explanation. */
      @media (max-width: 480px) {
        .option {
          grid-template-columns: 1fr;
          padding: 9px 10px;
        }
        .description,
        .note {
          grid-column: 1;
        }
      }
    `,
  ],
})
export class CommandMenuComponent {
  readonly kind = input.required<CommandKind>();
  readonly options = input.required<readonly CommandOption[]>();
  /** The id of the command the arrow keys are on. */
  readonly active = input<string | null>(null);
  readonly listId = input.required<string>();
  /** Shown without options: the list is loading, did not load, or no name matches. */
  readonly emptyText = input<I18nText | null>(null);
  readonly choose = output<CommandOption>();

  protected readonly lang = inject(LanguageService).lang;
  private readonly host: ElementRef<HTMLElement> = inject(ElementRef);

  constructor() {
    afterRenderEffect(() => {
      if (this.active() !== null) {
        this.options();
        this.host.nativeElement
          .querySelector('[aria-selected="true"]')
          ?.scrollIntoView?.({ block: 'nearest' });
      }
    });
  }

  protected idOf(option: CommandOption): string {
    return optionId(this.listId(), option.command);
  }

  protected nameOf(option: CommandOption): string {
    return typedName(option.command, this.lang());
  }
}
