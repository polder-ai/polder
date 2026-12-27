/**
 * The `@` sources and `/` actions of the chat box (#480, ADR 0030): the chips of the picked
 * sources, the menu, and what a typed prefix does when the question is sent.
 *
 * A chunk of its own. ChatInputComponent loads it with the first `@` or `/`, or when a question
 * comes back with its picks, and hands it a ComposerHandle. This component's nearest positioned
 * parent is the chat box, where the menu opens upwards.
 *
 *   - Menu: open while the caret is in a prefix at the start of the text. Arrows move, Enter and
 *     Tab choose, Escape closes it until another prefix is typed. A source becomes a chip; an
 *     action runs at once. Commands the user's role does not grant are only in `/help`.
 *   - Sending: prefixes at the start of the text work without the menu. They become picks or an
 *     action and never reach the question. A command that is known but cannot be used, or a name
 *     that is nearly one, keeps the text and says why: a question is never sent to more sources
 *     than it names. While the list of commands loads the question waits; when it does not load,
 *     or another chat or project is chosen meanwhile, the text stays. A gateway without commands
 *     gets the text as typed, and no question with chips: it would ignore the picks.
 *   - Chips count for one question. "Remember for this chat" keeps them until another chat is on
 *     screen; that lives in memory only. A question that is still in the box keeps its chips.
 *
 * Every check here is for the user's benefit. The gateway checks each question and action again.
 */

import {
  Component,
  type Signal,
  ViewContainerRef,
  computed,
  effect,
  inject,
  input,
  linkedSignal,
  signal,
  untracked,
} from '@angular/core';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import type { CommandInfo, SourcePick } from '@polder-ai/shared-types';

import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { LanguageService } from '../../i18n/language.service';
import { SetupApiError, SetupApiService } from '../../pages/setup/setup-api.service';
import { ChatConversationFiles } from '../../services/chat-conversation-files.service';
import { ChatService } from '../../services/chat.service';
import {
  PREFIX_OF,
  matchCommands,
  nearMiss,
  openPrefix,
  parsePrefixes,
  startsWithPrefix,
  typedName,
} from '../../services/command-prefix.util';
import { CommandsService } from '../../services/commands.service';
import { IncognitoService } from '../../services/incognito.service';
import { CommandMenuComponent, type CommandOption, optionId } from './command-menu.component';
import type { ComposerHandle } from './composer-handle';

const CONVERSATION: SourcePick = 'conversation';
/** The reasons that have a text of their own (`chat.commands.reason.*`). */
const KNOWN_REASONS: readonly string[] = [
  'role',
  'agent_unavailable',
  'model_unavailable',
  'projects_off',
  'calculation_off',
  'incognito_off',
  'single_user_only',
];
/** Reasons that can be out of date: they warn, and the command still works (ADR 0030). */
const WARNINGS: readonly string[] = ['agent_unavailable', 'model_unavailable'];

let nextInstance = 0;

function reason(name: string): I18nText {
  return i18nText(`chat.commands.reason.${name}`);
}

@Component({
  selector: 'pl-command-bar',
  imports: [CommandMenuComponent, TranslocoPipe],
  template: `
    @if (chips().length > 0) {
      <div
        class="chips"
        role="group"
        data-testid="source-chips"
        [attr.aria-label]="'chat.commands.picked' | transloco"
      >
        @for (chip of chips(); track chip.id) {
          <span class="chip" [attr.data-pick]="chip.id">
            <span class="chip-name">{{ chip.name }}</span>
            <button
              type="button"
              class="chip-remove"
              [attr.aria-label]="'chat.commands.remove' | transloco: { name: chip.name }"
              [attr.title]="'chat.commands.remove' | transloco: { name: chip.name }"
              (click)="remove(chip)"
            >
              <svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">
                <path d="M6 6l12 12M18 6L6 18" />
              </svg>
            </button>
          </span>
        }
        <button
          type="button"
          class="keep"
          data-testid="keep-picks"
          [attr.aria-pressed]="keep()"
          (click)="toggleKeep()"
        >
          @if (keep()) {
            <svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">
              <path d="M5 13l4 4L19 7" />
            </svg>
          }
          {{ 'chat.commands.keep' | transloco }}
        </button>
      </div>
    }
    @if (menu(); as open) {
      <pl-command-menu
        [kind]="open.kind"
        [options]="options()"
        [active]="active()?.command?.id ?? null"
        [listId]="listId"
        [emptyText]="emptyText()"
        (choose)="choose($event)"
      />
    }
    <p class="visually-hidden" role="status" aria-live="polite" data-testid="command-announcer">
      {{ announcement() }}
    </p>
  `,
  styles: [
    `
      :host {
        display: contents;
      }
      .chips {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 6px;
      }
      .chip,
      .keep {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        min-height: 28px;
        box-sizing: border-box;
        border-radius: 999px;
        font-size: 0.85rem;
        font-weight: 500;
      }
      .chip {
        max-width: 100%;
        padding: 1px 3px 1px 10px;
        border: 1px solid var(--pl-border);
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      .chip-name {
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }
      .chip-remove {
        display: inline-flex;
        flex: none;
        align-items: center;
        justify-content: center;
        width: 24px;
        height: 24px;
        padding: 0;
        border: none;
        border-radius: 50%;
        background: transparent;
        color: var(--pl-fg-muted);
        cursor: pointer;
      }
      .chip-remove:hover,
      .chip-remove:focus-visible {
        color: var(--pl-fg);
      }
      .keep {
        padding: 2px 10px;
        border: 1px solid var(--pl-border);
        background: transparent;
        color: var(--pl-fg-muted);
        cursor: pointer;
      }
      .keep:hover {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      .keep[aria-pressed='true'] {
        border-color: var(--pl-accent);
        color: var(--pl-fg);
      }
      svg {
        fill: none;
        stroke: currentColor;
        stroke-width: 2;
        stroke-linecap: round;
        stroke-linejoin: round;
      }
      @media (pointer: coarse) {
        .chip,
        .keep {
          min-height: 36px;
        }
        .chip-remove {
          width: 32px;
          height: 32px;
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
    `,
  ],
})
export class CommandBarComponent {
  readonly composer = input.required<ComposerHandle>();

  private readonly registry = inject(CommandsService);
  private readonly chat = inject(ChatService);
  private readonly incognito = inject(IncognitoService);
  private readonly setup = inject(SetupApiService);
  /** The files of the chat on screen; provided by the chat page. */
  private readonly files = inject(ChatConversationFiles, { optional: true });
  private readonly i18n = inject(TranslocoService);
  private readonly lang = inject(LanguageService).lang;
  private readonly view = inject(ViewContainerRef);

  readonly listId = `pl-command-menu-${nextInstance++}`;

  /** The picked sources stay after a question, until another chat is on screen. */
  protected readonly keep = signal<boolean>(false);
  /** The start of the prefix whose menu Escape closed; null for none. */
  private readonly dismissed = signal<number | null>(null);
  /** The text field lost the focus, so the menu is closed. */
  private readonly blurred = signal<boolean>(false);
  /** The last change of the chips, for screen readers. */
  private readonly said = signal<string>('');
  /** A question waits for the list of commands. */
  private waiting = false;
  /** The answer to `/retry-failed` is still out. */
  private retrying = false;

  private readonly commands = computed(() => this.registry.state().commands);

  protected readonly chips = computed(() =>
    this.composer()
      .picks()
      .map((id) => ({ id, name: this.nameOf(id) })),
  );

  /** The prefix at the caret, whether or not its menu was closed. */
  private readonly prefix = computed(() => {
    const composer = this.composer();
    // An older gateway has no commands: nothing to choose from, and `@` is only text.
    return this.registry.state().status === 'absent'
      ? null
      : openPrefix(composer.text(), composer.caret(), this.commands());
  });
  protected readonly menu = computed(() => {
    const prefix = this.prefix();
    return prefix && !this.blurred() && prefix.start !== this.dismissed() ? prefix : null;
  });
  /**
   * The list of commands is needed: chips, or a text that starts with `@` or `/`. Never derived
   * from the list itself or its state, or loading it could ask for loading it again.
   */
  private readonly needsList = computed<boolean>(
    () => this.composer().picks().length > 0 || /^[\s\p{Cf}]*[@/]/u.test(this.composer().text()),
  );

  /** The menu's commands: what can be used first, then the rest with the reason. */
  protected readonly options = computed<readonly CommandOption[]>(() => {
    const menu = this.menu();
    if (!menu) {
      return [];
    }
    const options = matchCommands(this.commands(), menu.kind, menu.query)
      .filter((c) => c.reason !== 'role')
      .map((c) => this.optionOf(c));
    return [...options.filter((o) => !o.block), ...options.filter((o) => o.block)];
  });

  /** Starts on the first option again whenever what was typed changes the list. */
  private readonly activeIndex = linkedSignal<string, number>({
    source: () =>
      this.options()
        .map((o) => o.command.id)
        .join(),
    computation: () => 0,
  });
  protected readonly active = computed<CommandOption | null>(
    () => this.options()[this.activeIndex()] ?? null,
  );

  /** What the text field points at while there is a list; both null without one. */
  readonly openListId: Signal<string | null> = computed(() =>
    this.options().length > 0 ? this.listId : null,
  );
  readonly activeOptionId: Signal<string | null> = computed(() => {
    const active = this.active();
    return active ? optionId(this.listId, active.command) : null;
  });

  protected readonly emptyText = computed<I18nText | null>(() => {
    const menu = this.menu();
    if (!menu) {
      return null;
    }
    switch (this.registry.state().status) {
      case 'ready':
        // A name that exists and is not in the menu is one the role does not grant.
        return matchCommands(this.commands(), menu.kind, menu.query).length > 0
          ? reason('role')
          : (this.didYouMean('nearMatch', PREFIX_OF[menu.kind] + menu.query) ??
              i18nText('chat.commands.noMatch', { name: PREFIX_OF[menu.kind] + menu.query }));
      case 'failed':
        return i18nText('chat.commands.loadFailedMenu');
      default:
        return i18nText('chat.commands.loading');
    }
  });

  /**
   * The one polite live region: how many options there are, else what an action did, else the
   * last change of a chip. (An error in the chat box is an alert of its own.)
   */
  protected readonly announcement = computed<string>(() => {
    this.lang();
    if (!this.menu()) {
      const notice = this.composer().notice();
      return notice?.kind === 'info'
        ? this.i18n.translate(notice.text.key, notice.text.params)
        : this.said();
    }
    const count = this.options().length;
    const empty = this.emptyText();
    if (count === 0 && empty) {
      return this.i18n.translate(empty.key, empty.params);
    }
    return count === 1
      ? this.i18n.translate('chat.commands.countOne')
      : this.i18n.translate('chat.commands.count', { count });
  });

  constructor() {
    // A missing or old list loads when it is needed.
    effect(() => {
      if (this.needsList()) {
        untracked(() => this.registry.refresh());
      }
    });
    // The prefix is gone (sent, deleted, or finished with a space): the next one opens a menu.
    effect(() => {
      if (this.prefix() === null) {
        this.dismissed.set(null);
      }
    });
    // "Keep" belongs to the chips it was chosen for.
    effect(() => {
      if (this.chips().length === 0) {
        this.keep.set(false);
      }
    });
    // Another chat on screen: kept picks belonged to the previous one. The picks of a question that
    // is still in the box stay with it, or it would search every source.
    let surface = this.chat.surface();
    effect(() => {
      const now = this.chat.surface();
      if (now === surface) {
        return;
      }
      surface = now;
      untracked(() => {
        const composer = this.composer();
        if (composer.text().trim() === '') {
          composer.picks.set([]);
        }
        this.keep.set(false);
        composer.notice.set(null);
      });
    });
  }

  // ------------------------------------------------------------- the text field

  /** A key in the text field; true when the menu took it. */
  onKeydown(event: KeyboardEvent): boolean {
    const menu = this.menu();
    if (!menu) {
      return false;
    }
    const count = this.options().length;
    switch (event.key) {
      case 'ArrowDown':
      case 'ArrowUp':
        if (count === 0) {
          return false;
        }
        this.activeIndex.update((i) => (i + (event.key === 'ArrowDown' ? 1 : count - 1)) % count);
        return true;
      case 'Enter':
      case 'Tab': {
        const active = this.active();
        if (!active || event.shiftKey || (event.key === 'Tab' && active.block)) {
          // Shift+Enter is a new line, and Tab moves on when there is nothing to choose.
          return false;
        }
        this.choose(active);
        return true;
      }
      case 'Escape':
        this.dismissed.set(menu.start);
        return true;
      default:
        return false;
    }
  }

  /** The text field got or lost the focus; choosing an option never takes it. */
  onFocusChange(focused: boolean): void {
    this.blurred.set(!focused);
  }

  /** Said when a chip goes with Backspace or its button. */
  announceRemoved(id: SourcePick): void {
    this.said.set(this.i18n.translate('chat.commands.removed', { name: this.nameOf(id) }));
  }

  // -------------------------------------------------------------------- the menu

  protected choose(option: CommandOption): void {
    const menu = this.menu();
    if (!menu || option.block) {
      // Stays open: the option says what is missing, and nothing was picked.
      return;
    }
    const composer = this.composer();
    const text = composer.text();
    const before = text.slice(0, menu.start);
    composer.setText(before + text.slice(menu.end).trimStart(), before.length);
    composer.notice.set(null);
    if (option.command.kind === 'source') {
      this.pick([option.command.id]);
    } else {
      this.run(option.command, composer.text().trim());
    }
  }

  protected remove(chip: { id: SourcePick }): void {
    const composer = this.composer();
    composer.picks.update((picks) => picks.filter((id) => id !== chip.id));
    composer.notice.set(null);
    this.announceRemoved(chip.id);
    composer.focus();
  }

  protected toggleKeep(): void {
    this.keep.update((on) => !on);
  }

  // --------------------------------------------------------------------- sending

  /** Sends the text of the chat box, with what its prefixes and chips say. */
  async submit(): Promise<void> {
    const composer = this.composer();
    if (this.waiting) {
      return;
    }
    const text = composer.text();
    let commands: readonly CommandInfo[] = [];
    if (startsWithPrefix(text) || composer.picks().length > 0) {
      const destination = this.destination();
      if (this.registry.state().status !== 'ready') {
        composer.notice.set({ kind: 'info', text: i18nText('chat.commands.loading') });
      }
      this.waiting = true;
      const state = await this.registry.settled();
      this.waiting = false;
      composer.notice.set(null);
      if (composer.text() !== text || composer.locked()) {
        // Changed meanwhile: the user sends it again when it is ready.
        return;
      }
      if (this.destination() !== destination) {
        this.refuse(i18nText('chat.commands.moved'));
        return;
      }
      if (state.status === 'failed') {
        this.refuse(i18nText('chat.commands.loadFailed'));
        return;
      }
      if (state.status === 'absent' && composer.picks().length > 0) {
        this.refuse(i18nText('chat.commands.absent'));
        return;
      }
      commands = state.commands;
    }
    const parsed = parsePrefixes(text, commands);
    if (parsed.commands.length === 0 && this.active()) {
      // Enter came before the menu did, on half a name: the menu is there now.
      return;
    }
    const almost = this.didYouMean('nearMiss', parsed.rest);
    if (almost) {
      this.refuse(almost);
      return;
    }
    const actions = parsed.commands.filter((c) => c.kind === 'action');
    const sources = parsed.commands.filter((c) => c.kind === 'source').map((c) => c.id);
    if (actions.length > 1) {
      this.refuse(i18nText('chat.commands.oneAction'));
      return;
    }
    const action = actions[0] ?? null;
    const asks = action === null || action.id === 'calculate';
    const chips = asks ? composer.picks().flatMap((id) => this.find(id) ?? []) : [];
    const blocked = [...parsed.commands, ...chips]
      .map((c) => this.optionOf(c))
      .find((o) => o.block);
    if (blocked?.block) {
      this.refuse(
        i18nText('chat.commands.blocked', {
          name: typedName(blocked.command, this.lang()),
          reason: blocked.block,
        }),
      );
      return;
    }
    if (parsed.commands.length > 0) {
      this.pick(sources);
      composer.setText(parsed.rest, parsed.rest.length);
    }
    if (action) {
      this.run(action, parsed.rest);
    }
    if (asks && parsed.rest) {
      composer.send(parsed.rest);
      if (!this.keep()) {
        composer.picks.set([]);
      }
    }
  }

  private pick(ids: readonly SourcePick[]): void {
    const composer = this.composer();
    const added = ids.filter((id, i) => !composer.picks().includes(id) && ids.indexOf(id) === i);
    if (added.length > 0) {
      composer.picks.update((picks) => [...picks, ...added]);
      const names = new Intl.ListFormat(this.lang(), { type: 'conjunction' }).format(
        added.map((id) => this.nameOf(id)),
      );
      this.said.set(this.i18n.translate('chat.commands.added', { names }));
    }
  }

  /** What a question that is sent now goes to: the chat on screen and the chosen project. */
  private destination(): string {
    return `${this.chat.surface()} ${this.chat.projectId() ?? ''}`;
  }

  /** The text `chat.commands.<key>` when `text` starts with what is nearly a name, else null. */
  private didYouMean(key: 'nearMatch' | 'nearMiss', text: string): I18nText | null {
    const near = nearMiss(text, this.commands());
    return (
      near &&
      i18nText(`chat.commands.${key}`, {
        typed: near.typed,
        name: typedName(near.command, this.lang()),
      })
    );
  }

  private refuse(text: I18nText): void {
    this.composer().notice.set({ kind: 'error', text });
  }

  // --------------------------------------------------------------------- actions

  /** Runs an action; `rest` is the text that is in the box next to it. */
  private run(command: CommandInfo, rest: string): void {
    switch (command.id) {
      case 'calculate':
        this.composer().startCalculation();
        break;
      case 'incognito':
        void this.startIncognito(typedName(command, this.lang()), rest);
        break;
      case 'retry-failed':
        void this.retryFailed();
        break;
      case 'help':
        void this.openHelp();
        break;
      default:
        // A newer gateway: this web app does not know how to do it.
        this.refuse(reason('other'));
    }
  }

  /**
   * Starts an incognito chat with `rest` in the box; Enter sends it there. When no session was
   * opened the prefix comes back in front of it, so the same text is not sent to a saved chat by
   * a second Enter.
   */
  private async startIncognito(typed: string, rest: string): Promise<void> {
    const composer = this.composer();
    const surface = this.chat.surface();
    composer.setText(`${typed} ${rest}`.trimEnd(), 0);
    await this.incognito.start();
    await this.until(() => !this.incognito.starting());
    const started = this.incognito.active() && this.chat.surface() !== surface;
    const text = started ? rest : `${typed} ${rest}`.trimEnd();
    composer.setText(text, text.length);
    if (!started && !this.incognito.active() && !this.incognito.notice()) {
      this.refuse(reason('incognito_off'));
    }
    composer.focus();
  }

  /** Resolves once `done` holds. */
  private until(done: () => boolean): Promise<void> {
    return new Promise((resolve) => {
      const ref = effect(
        () => {
          if (done()) {
            ref.destroy();
            resolve();
          }
        },
        { injector: this.view.injector },
      );
    });
  }

  private async retryFailed(): Promise<void> {
    if (this.retrying) {
      return;
    }
    const notice = this.composer().notice;
    this.retrying = true;
    try {
      const answer = await this.setup.index(undefined, { retryFailed: true });
      const count = answer.filesToRetry;
      notice.set({
        kind: 'info',
        text:
          answer.index === 'already-running'
            ? i18nText('admin.indexing.retryAlreadyRunning')
            : count == null
              ? i18nText('admin.indexing.retryStarted')
              : i18nText('admin.indexing.retryStartedCount', { count }),
      });
    } catch (err) {
      this.refuse(
        err instanceof SetupApiError
          ? err.signIn
            ? reason('single_user_only')
            : err.text
          : i18nText('errors.unknown'),
      );
    } finally {
      this.retrying = false;
    }
  }

  private async openHelp(): Promise<void> {
    try {
      const { CommandHelpComponent } = await import('../command-help/command-help.component');
      const ref = this.view.createComponent(CommandHelpComponent);
      ref.setInput(
        'options',
        this.commands().map((c) => this.optionOf(c)),
      );
      ref.instance.closed.subscribe(() => {
        ref.destroy();
        this.composer().focus();
      });
    } catch {
      this.refuse(i18nText('chat.commands.loadFailed'));
    }
  }

  // ----------------------------------------------------------- what can be used

  private find(id: string): CommandInfo | undefined {
    return this.commands().find((c) => c.kind === 'source' && c.id === id);
  }

  private nameOf(id: SourcePick): string {
    const command = this.find(id);
    return command ? typedName(command, this.lang()) : `@${id}`;
  }

  private optionOf(command: CommandInfo): CommandOption {
    const code = command.available ? null : (command.reason ?? 'other');
    if (code !== null && !WARNINGS.includes(code)) {
      return {
        command,
        block: reason(KNOWN_REASONS.includes(code) ? code : 'other'),
        warning: null,
      };
    }
    return {
      command,
      block: this.blockNow(command),
      warning: code === null ? null : reason(code),
    };
  }

  /** Why a command that the gateway allows cannot be used in the chat on screen. */
  private blockNow(command: CommandInfo): I18nText | null {
    const incognito = this.chat.incognito();
    if (command.kind === 'source') {
      if (incognito && command.id !== CONVERSATION) {
        return reason('incognito_sources');
      }
      if (this.chat.projectId() !== null) {
        return reason('project_chosen');
      }
      if (command.id === CONVERSATION && this.hasNoFiles(incognito)) {
        return reason('no_files');
      }
      return null;
    }
    if (command.id === 'calculate' && !this.composer().calculateReady()) {
      return incognito
        ? reason('incognito_calculate')
        : this.chat.projectId() === null
          ? i18nText('chat.input.calculateNone')
          : reason('calculation_off');
    }
    return null;
  }

  /**
   * True when it is certain that there is nothing to search: a new chat or an incognito session
   * without a file. The files of a saved chat may still be loading, so the gateway decides there.
   */
  private hasNoFiles(incognito: boolean): boolean {
    return incognito
      ? this.incognito.uploads().length === 0
      : this.chat.threadId() === null && (this.files?.uploads().length ?? 0) === 0;
  }
}
