/**
 * The overview of `/help` (#480, ADR 0030): every `@` source and `/` action with its names, an
 * explanation, an example, and why it cannot be used now. Commands the user's role does not
 * grant are listed here too (the menu leaves them out), so the overview answers "why is it not
 * in my menu?".
 *
 * A modal dialog in a chunk of its own; the command bar creates it and destroys it on `closed`.
 * Focus moves to the close button and Tab stays inside. Escape and a click beside it close it.
 */

import {
  Component,
  ElementRef,
  afterNextRender,
  computed,
  inject,
  input,
  output,
  viewChild,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { CommandKind } from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { LanguageService } from '../../i18n/language.service';
import { PREFIX_OF, allNames, typedName } from '../../services/command-prefix.util';
import type { CommandOption } from '../command-menu/command-menu.component';
import { trapTabKey } from '../dialog-focus.util';

@Component({
  selector: 'pl-command-help',
  imports: [TranslocoPipe, I18nTextPipe],
  host: { '(document:keydown)': 'onKeydown($event)' },
  template: `
    <div class="backdrop" (click)="closed.emit()">
      <div
        #dialog
        class="dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="pl-command-help-title"
        data-testid="command-help"
        (click)="$event.stopPropagation()"
      >
        <header class="head">
          <h2 id="pl-command-help-title">{{ 'chat.commands.help.title' | transloco }}</h2>
          <button #close type="button" class="pl-btn" (click)="closed.emit()">
            {{ 'common.actions.close' | transloco }}
          </button>
        </header>
        <div class="body" tabindex="0" role="region" aria-labelledby="pl-command-help-title">
          <p class="intro">{{ 'chat.commands.help.intro' | transloco }}</p>
          @for (section of sections(); track section.kind) {
            <section [attr.aria-labelledby]="'pl-command-help-' + section.kind">
              <h3 [id]="'pl-command-help-' + section.kind">
                {{ 'chat.commands.help.' + section.kind + '.title' | transloco }}
              </h3>
              <p class="section-text">
                {{ 'chat.commands.help.' + section.kind + '.text' | transloco }}
              </p>
              <ul>
                @for (entry of section.entries; track entry.option.command.id) {
                  <li [attr.data-command]="entry.option.command.id">
                    <p class="names">
                      <strong>{{ entry.name }}</strong>
                      @if (entry.others) {
                        <span class="others">
                          {{ 'chat.commands.help.also' | transloco: { names: entry.others } }}
                        </span>
                      }
                    </p>
                    <p>{{ entry.option.command.description[lang()] }}</p>
                    <p class="example">
                      <span class="example-label">
                        {{ 'chat.commands.help.example' | transloco }}
                      </span>
                      <code>{{ entry.option.command.example[lang()] }}</code>
                    </p>
                    @if (entry.option.block; as why) {
                      <p class="note">
                        {{ 'chat.commands.help.unavailable' | transloco }} {{ why | plText }}
                      </p>
                    } @else if (entry.option.warning; as why) {
                      <p class="note">{{ why | plText }}</p>
                    }
                  </li>
                }
              </ul>
            </section>
          }
        </div>
      </div>
    </div>
  `,
  styles: [
    `
      .backdrop {
        position: fixed;
        inset: 0;
        z-index: 1000;
        display: flex;
        align-items: center;
        justify-content: center;
        background: rgba(0, 0, 0, 0.45);
      }
      .dialog {
        display: flex;
        flex-direction: column;
        box-sizing: border-box;
        width: min(640px, calc(100% - 24px));
        max-height: min(760px, calc(100dvh - 24px));
        background: var(--pl-bg);
        color: var(--pl-fg);
        border: 1px solid var(--pl-border);
        border-radius: 12px;
        box-shadow: 0 8px 32px rgba(0, 0, 0, 0.18);
        overflow: hidden;
      }
      .head {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        padding: 16px 20px 12px;
        border-bottom: 1px solid var(--pl-border);
      }
      h2,
      h3,
      p,
      ul {
        margin: 0;
      }
      h2 {
        font-size: 1.1rem;
        line-height: 1.3;
      }
      h3 {
        font-size: 1.02rem;
      }
      .body {
        padding: 14px 20px 20px;
        overflow-y: auto;
        font-size: 0.9rem;
        line-height: 1.5;
      }
      .body:focus-visible {
        outline-offset: -2px;
      }
      .intro,
      .section-text {
        color: var(--pl-fg-muted);
      }
      section {
        margin-top: 24px;
      }
      ul {
        padding: 0;
        list-style: none;
      }
      li {
        padding: 12px 0;
        border-bottom: 1px solid var(--pl-border);
        overflow-wrap: anywhere;
      }
      li:last-child {
        padding-bottom: 0;
        border-bottom: none;
      }
      .others,
      .example-label {
        color: var(--pl-fg-muted);
        font-size: 0.82rem;
      }
      .others {
        margin-left: 6px;
      }
      code {
        padding: 1px 5px;
        border-radius: 4px;
        background: var(--pl-bg-muted);
        font-family: inherit;
        font-size: 0.86rem;
        box-decoration-break: clone;
        -webkit-box-decoration-break: clone;
      }
      .note {
        color: var(--pl-accent-special-text);
        font-size: 0.85rem;
      }
      @media (pointer: coarse) {
        .head .pl-btn {
          min-height: 44px;
        }
      }
    `,
  ],
})
export class CommandHelpComponent {
  readonly options = input.required<readonly CommandOption[]>();
  readonly closed = output<void>();

  protected readonly lang = inject(LanguageService).lang;
  private readonly dialog = viewChild.required<ElementRef<HTMLElement>>('dialog');
  private readonly close = viewChild.required<ElementRef<HTMLButtonElement>>('close');

  protected readonly sections = computed(() => {
    const lang = this.lang();
    return (['source', 'action'] satisfies CommandKind[]).map((kind) => ({
      kind,
      entries: this.options()
        .filter((o) => o.command.kind === kind)
        .map((option) => ({
          option,
          name: typedName(option.command, lang),
          others: allNames(option.command)
            .filter((name) => name !== option.command.names[lang])
            .map((name) => PREFIX_OF[kind] + name)
            .join(', '),
        })),
    }));
  });

  constructor() {
    afterNextRender(() => this.close().nativeElement.focus());
  }

  protected onKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape') {
      event.preventDefault();
      this.closed.emit();
      return;
    }
    trapTabKey(event, this.dialog().nativeElement);
  }
}
