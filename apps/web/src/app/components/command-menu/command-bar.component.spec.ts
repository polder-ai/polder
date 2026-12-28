/**
 * `@` sources and `/` actions in the chat box (#480), through ChatInputComponent: the menu and
 * its keys, the chips, and above all what is sent. A question must never go to more sources than
 * it names, so every case in which a pick cannot be honored checks that nothing was sent.
 */

import { signal } from '@angular/core';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import type { CommandInfo, CommandKind, CommandsResponse } from '@polder-ai/shared-types';
import { HttpErrorResponse } from '@angular/common/http';
import { type Observable, Subject, of, throwError } from 'rxjs';

import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { LanguageService } from '../../i18n/language.service';
import { SetupApiService } from '../../pages/setup/setup-api.service';
import { ApiService } from '../../services/api.service';
import { ChatService } from '../../services/chat.service';
import { IncognitoService } from '../../services/incognito.service';
import { ChatInputComponent } from '../chat-input.component';

function command(
  id: string,
  kind: CommandKind,
  en: string,
  nl: string,
  extra: Partial<CommandInfo> = {},
): CommandInfo {
  return {
    id,
    kind,
    names: { en, nl },
    aliases: { en: [], nl: [] },
    description: { en: `About ${en}`, nl: `Over ${nl}` },
    example: { en: `${en} example`, nl: `${nl} voorbeeld` },
    available: true,
    ...extra,
  };
}

const JIRA = command('jira', 'source', 'jira', 'jira');
const DOCUMENTS = command('filesystem', 'source', 'documents', 'documenten');
const CHAT_FILES = command('conversation', 'source', 'chat-files', 'chatbestanden');
const CALCULATE = command('calculate', 'action', 'calculate', 'bereken');
const INCOGNITO = command('incognito', 'action', 'incognito', 'incognito');
const RETRY = command('retry-failed', 'action', 'retry-failed', 'opnieuw-proberen');
const HELP = command('help', 'action', 'help', 'hulp');
const ALL = [JIRA, DOCUMENTS, CHAT_FILES, CALCULATE, INCOGNITO, RETRY, HELP];

const without = (command: CommandInfo, reason: CommandInfo['reason']): CommandInfo[] =>
  ALL.map((c) => (c === command ? { ...c, available: false, reason } : c));

describe('commands in the chat box', () => {
  let fixture: ComponentFixture<ChatInputComponent>;
  let sent: string[];
  let picked: { question: string; picks: readonly string[] }[];
  let calculations: string[];
  const getCommands = vi.fn<() => Observable<CommandsResponse>>();
  const index = vi.fn();
  const chat = {
    incognito: signal(false),
    projectId: signal<string | null>(null),
    surface: signal(0),
    threadId: signal<string | null>('t1'),
  };
  const incognito = {
    active: signal(false),
    starting: signal(false),
    notice: signal<unknown>(null),
    uploads: signal<unknown[]>([]),
    start: vi.fn<() => Promise<void>>(),
  };

  const root = () => fixture.nativeElement as HTMLElement;
  const q = <T extends HTMLElement>(id: string) => root().querySelector<T>(`[data-testid="${id}"]`);
  const field = () => root().querySelector<HTMLTextAreaElement>('#pl-chat-input-textarea')!;
  const names = () =>
    [...root().querySelectorAll('[role="option"]')].map((o) => o.getAttribute('data-command'));
  const active = () => root().querySelector('[aria-selected="true"]')?.getAttribute('data-command');
  const chips = () =>
    [...root().querySelectorAll('[data-pick]')].map((c) => c.textContent?.trim() ?? '');
  const notice = () => q('composer-notice')?.textContent?.trim() ?? null;
  const nothingSent = () => expect([sent, picked, calculations]).toEqual([[], [], []]);

  async function settle(): Promise<void> {
    for (let i = 0; i < 4; i++) {
      fixture.detectChanges();
      await fixture.whenStable();
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
    fixture.detectChanges();
  }

  async function build(
    commands: CommandInfo[] = ALL,
    inputs: Record<string, unknown> = {},
  ): Promise<void> {
    getCommands.mockReturnValue(of({ commands }));
    TestBed.configureTestingModule({
      imports: [ChatInputComponent],
      providers: [
        { provide: ApiService, useValue: { getCommands } },
        { provide: ChatService, useValue: chat },
        { provide: IncognitoService, useValue: incognito },
        { provide: SetupApiService, useValue: { index } },
      ],
    });
    fixture = TestBed.createComponent(ChatInputComponent);
    document.body.append(fixture.nativeElement);
    for (const [name, value] of Object.entries(inputs)) {
      fixture.componentRef.setInput(name, value);
    }
    fixture.componentInstance.submitQuestion.subscribe((text) => sent.push(text));
    fixture.componentInstance.submitPicked.subscribe((q) => picked.push(q));
    fixture.componentInstance.submitCalculation.subscribe((text) => calculations.push(text));
    await settle();
    field().focus();
  }

  async function type(text: string, caret = text.length): Promise<void> {
    field().value = text;
    field().setSelectionRange(caret, caret);
    field().dispatchEvent(new Event('input'));
    await settle();
  }

  async function press(key: string, init: KeyboardEventInit = {}): Promise<KeyboardEvent> {
    const event = new KeyboardEvent('keydown', { key, cancelable: true, bubbles: true, ...init });
    field().dispatchEvent(event);
    await settle();
    return event;
  }

  /** Types the text and sends it with the button: no menu in between. */
  async function send(text: string): Promise<void> {
    await type(text);
    field().blur();
    q<HTMLButtonElement>('composer-send')!.click();
    await settle();
  }

  beforeEach(() => {
    sent = [];
    picked = [];
    calculations = [];
    getCommands.mockReset();
    index.mockReset();
    chat.incognito.set(false);
    chat.projectId.set(null);
    chat.threadId.set('t1');
    incognito.active.set(false);
    incognito.starting.set(false);
    incognito.uploads.set([]);
    incognito.start.mockReset().mockResolvedValue(undefined);
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => {
    fixture.nativeElement.remove();
    localStorage.removeItem(LANG_STORAGE_KEY);
    vi.restoreAllMocks();
  });

  describe('the menu', () => {
    it('is a listbox the text field points at, while the focus stays there', async () => {
      await build();
      expect(field().getAttribute('aria-autocomplete')).toBe('list');
      expect(field().hasAttribute('role')).toBe(false);
      expect(field().hasAttribute('aria-controls')).toBe(false);
      expect(getCommands).not.toHaveBeenCalled();
      await type('@');
      const list = q('command-menu')!;
      expect(list.getAttribute('role')).toBe('listbox');
      expect(field().getAttribute('aria-controls')).toBe(list.id);
      expect(names()).toEqual(['jira', 'filesystem', 'conversation']);
      expect(field().getAttribute('aria-activedescendant')).toBe(
        root().querySelector('[aria-selected="true"]')!.id,
      );
      expect(document.activeElement).toBe(field());
      expect(q('command-announcer')!.textContent).toContain('3 options');
    });

    it('moves with the arrows and closes with Escape until the next prefix', async () => {
      await build();
      await type('@');
      await press('ArrowDown');
      expect(active()).toBe('filesystem');
      await press('ArrowUp');
      await press('ArrowUp');
      expect(active()).toBe('conversation');
      expect((await press('Escape')).defaultPrevented).toBe(true);
      expect(q('command-menu')).toBeNull();
      expect(field().hasAttribute('aria-controls')).toBe(false);
      await type('@j');
      expect(q('command-menu')).toBeNull();
      await type('');
      await type('/');
      expect(names()).toContain('help');
    });

    it('leaves the keys alone while it is closed', async () => {
      await build();
      await type('@jira what?');
      expect((await press('ArrowDown')).defaultPrevented).toBe(false);
      expect((await press('Tab')).defaultPrevented).toBe(false);
    });

    it.each(['Enter', 'Tab'])('%s puts the active source in a chip', async (key) => {
      await build();
      await type('@doc');
      expect((await press(key)).defaultPrevented).toBe(true);
      expect(chips()).toEqual(['@documents']);
      expect(field().value).toBe('');
      expect(q('command-announcer')!.textContent).toContain('@documents added.');
      nothingSent();
    });

    it('takes only the prefix away in front of an existing question', async () => {
      await build();
      await type('@what is open?', 1);
      await press('Enter');
      expect(field().value).toBe('what is open?');
      expect(field().selectionStart).toBe(0);
      expect(chips()).toEqual(['@jira']);
    });

    it('opens for a second prefix that was typed before the list was there', async () => {
      await build();
      await type('@jira @doc');
      expect(names()).toEqual(['filesystem']);
      await press('Enter');
      expect(chips()).toEqual(['@documents']);
      expect(field().value).toBe('@jira ');
    });

    it('chooses with a click, without taking the focus from the text field', async () => {
      await build();
      await type('@');
      const option = root().querySelector<HTMLElement>('[data-command="filesystem"]')!;
      const down = new MouseEvent('mousedown', { bubbles: true, cancelable: true });
      option.dispatchEvent(down);
      expect(down.defaultPrevented).toBe(true);
      option.click();
      await settle();
      expect(chips()).toEqual(['@documents']);
    });

    it('shows a blocked command last with its reason, and does not choose it', async () => {
      await build(without(CALCULATE, 'calculation_off'));
      await type('/');
      expect(names().at(-1)).toBe('calculate');
      const option = root().querySelector('[data-command="calculate"]')!;
      expect(option.getAttribute('aria-disabled')).toBe('true');
      expect(option.textContent).toContain('Calculations are not available on this server.');
      await type('/calc');
      await press('Enter');
      expect(field().value).toBe('/calc');
      nothingSent();
    });

    it('warns about a service that is down, and still offers it', async () => {
      await build(without(JIRA, 'agent_unavailable'));
      await type('@jira');
      expect(q('command-menu')!.textContent).toContain('does not answer right now');
      await press('Enter');
      expect(chips()).toEqual(['@jira']);
    });

    it('leaves out what the role does not grant, which only /help lists', async () => {
      await build(without(JIRA, 'role'));
      await type('@');
      expect(names()).not.toContain('jira');
      await type('');
      await type('/help');
      await press('Enter');
      await settle();
      const entry = q('command-help')!.querySelector('[data-command="jira"]')!;
      expect(entry.textContent).toContain('Your role does not give access to this.');
    });

    it('shows Dutch names and texts, and finds the English name too', async () => {
      await build();
      TestBed.inject(LanguageService).set('nl');
      await type('@documents');
      expect(q('command-menu')!.textContent).toContain('@documenten');
      expect(q('command-menu')!.textContent).toContain('Over documenten');
    });
  });

  describe('sending', () => {
    it('turns typed prefixes into picks and sends the text without them', async () => {
      await build();
      await send('@JIRA @documenten what is open?');
      expect(picked).toEqual([{ question: 'what is open?', picks: ['jira', 'filesystem'] }]);
      expect(sent).toEqual([]);
      expect(chips()).toEqual([]);
      await send('and now?');
      expect(sent).toEqual(['and now?']);
    });

    it('sends an unknown name as text', async () => {
      await build();
      await send('@bob what did he say?');
      expect(sent).toEqual(['@bob what did he say?']);
    });

    it.each([
      '@jir what is open?',
      '@jira @documnts what is open?',
      '/jira what is open?',
      '@jira /documents what is open?',
      "@jira's open issues",
    ])('keeps %j, which is nearly a source, and asks what was meant', async (text) => {
      await build();
      await send(text);
      nothingSent();
      expect(field().value).toBe(text);
      expect(chips()).toEqual([]);
      expect(notice()).toMatch(/^Not sent\. .*Did you mean @(jira|documents)\?/);
    });

    it('says in the menu that a name is nearly one', async () => {
      await build();
      await type('@jirra');
      expect(q('command-announcer')!.textContent).toContain('Did you mean @jira?');
      await type('/jira');
      expect(q('command-announcer')!.textContent).toContain('Did you mean @jira?');
      await type('@bob');
      expect(q('command-announcer')!.textContent).toContain('It stays part of your question.');
    });

    it.each(['@jira,what is open?', '\u200b@jira what is open?'])(
      'sends %j to the source it names',
      async (text) => {
        await build();
        await send(text);
        expect(picked).toEqual([{ question: 'what is open?', picks: ['jira'] }]);
        expect(sent).toEqual([]);
      },
    );

    it.each<[string, CommandInfo[], () => void, string]>([
      ['role', without(JIRA, 'role'), () => undefined, 'Your role does not give access'],
      ['project', ALL, () => chat.projectId.set('p1'), 'A project is chosen under the box.'],
      ['incognito', ALL, () => chat.incognito.set(true), 'only pick its own files'],
    ])('keeps the text and says why: %s', async (_name, commands, arrange, why) => {
      arrange();
      await build(commands);
      await send('@jira what is open?');
      nothingSent();
      expect(field().value).toBe('@jira what is open?');
      expect(notice()).toContain('Not sent. @jira:');
      expect(notice()).toContain(why);
      expect(q('composer-notice')!.getAttribute('role')).toBe('alert');
      await type('@jira what');
      expect(notice()).toBeNull();
    });

    it('checks the chips again: a project chosen after the pick blocks the question', async () => {
      await build();
      await type('@jira');
      await press('Enter');
      chat.projectId.set('p1');
      await type('what is open?');
      await press('Enter');
      nothingSent();
      expect(chips()).toEqual(['@jira']);
      expect(notice()).toContain('A project is chosen');
    });

    it('refuses the files of a new chat without files', async () => {
      chat.threadId.set(null);
      await build();
      await send('@chat-files what?');
      nothingSent();
      expect(notice()).toContain('There are no files in this chat yet.');
    });

    it('waits for the list of commands, and drops the question when the text changed', async () => {
      const pending = new Subject<CommandsResponse>();
      await build();
      getCommands.mockReturnValue(pending);
      await send('@jira what is open?');
      nothingSent();
      expect(notice()).toBe('Loading the options…');
      pending.next({ commands: ALL });
      pending.complete();
      await settle();
      expect(picked).toEqual([{ question: 'what is open?', picks: ['jira'] }]);

      TestBed.resetTestingModule();
      picked = [];
      const second = new Subject<CommandsResponse>();
      await build();
      getCommands.mockReturnValue(second);
      await send('@jira what is open?');
      await type('@jira what is');
      second.next({ commands: ALL });
      second.complete();
      await settle();
      nothingSent();
    });

    it.each<[string, () => void]>([
      ['chat', () => chat.surface.update((n) => n + 1)],
      ['project', () => chat.projectId.set('p1')],
    ])('does not send a waiting question to another %s', async (_name, move) => {
      const pending = new Subject<CommandsResponse>();
      await build();
      getCommands.mockReturnValue(pending);
      await send('@bob what is open?');
      move();
      await settle();
      pending.next({ commands: ALL });
      pending.complete();
      await settle();
      nothingSent();
      expect(field().value).toBe('@bob what is open?');
      expect(notice()).toContain('Not sent: you opened another chat');
      // A second Enter asks it here.
      await press('Enter');
      expect(sent).toEqual(['@bob what is open?']);
    });

    it('does not send to another chat after waiting for its own chunk', async () => {
      await build(ALL, { destination: '1' });
      field().value = '@bob what is open?';
      field().dispatchEvent(new Event('input'));
      fixture.componentInstance.onSubmit(new Event('submit'));
      fixture.componentRef.setInput('destination', '2');
      await settle();
      nothingSent();
      expect(field().value).toBe('@bob what is open?');
      expect(notice()).toContain('Not sent: you opened another chat');
    });

    it('keeps the text when the list does not load', async () => {
      await build();
      getCommands.mockReturnValue(throwError(() => new HttpErrorResponse({ status: 503 })));
      await send('@jira what is open?');
      nothingSent();
      expect(field().value).toBe('@jira what is open?');
      expect(notice()).toContain('Your question was not sent');
      getCommands.mockReturnValue(of({ commands: ALL }));
      await send('@jira what is open?');
      expect(picked).toHaveLength(1);
    });

    it('sends plain text to a gateway without commands (404), and opens no menu', async () => {
      await build();
      getCommands.mockReturnValue(throwError(() => new HttpErrorResponse({ status: 404 })));
      await type('@');
      await type('@j');
      expect(root().querySelector('pl-command-menu')).toBeNull();
      // Asked once, not over and over while the text stays.
      expect(getCommands).toHaveBeenCalledTimes(1);
      await send('@jira what is open?');
      expect(sent).toEqual(['@jira what is open?']);
      expect(picked).toEqual([]);
    });
  });

  it('never sends picks to a gateway without commands (404): it would ignore them', async () => {
    await build();
    getCommands.mockReturnValue(throwError(() => new HttpErrorResponse({ status: 404 })));
    fixture.componentRef.setInput('preset', { tick: 1, value: 'what?', picks: ['jira'] });
    await settle();
    await press('Enter');
    nothingSent();
    expect(field().value).toBe('what?');
    expect(chips()).toEqual(['@jira']);
    expect(notice()).toContain('Not sent: this server cannot search only in the sources');
    root().querySelector<HTMLButtonElement>('.chip-remove')!.click();
    await settle();
    await press('Enter');
    expect(sent).toEqual(['what?']);
  });

  describe('chips', () => {
    async function pickJira(): Promise<void> {
      await type('@jira');
      await press('Enter');
    }

    it('Backspace at the start removes the last one, a held key does not', async () => {
      await build();
      await send('@jira @documents');
      expect(chips()).toEqual(['@jira', '@documents']);
      expect((await press('Backspace', { repeat: true })).defaultPrevented).toBe(false);
      expect(chips()).toHaveLength(2);
      await press('Backspace');
      expect(chips()).toEqual(['@jira']);
      await type('text');
      await press('Backspace');
      expect(chips()).toEqual(['@jira']);
    });

    it('has a named remove button that gives the focus back', async () => {
      await build();
      await pickJira();
      const remove = q('source-chips')!.querySelector<HTMLButtonElement>('.chip-remove')!;
      expect(remove.getAttribute('aria-label')).toBe('Remove @jira');
      remove.focus();
      remove.click();
      await settle();
      expect(chips()).toEqual([]);
      expect(document.activeElement).toBe(field());
    });

    it('stay with a question that is still in the box when another chat opens', async () => {
      await build();
      await pickJira();
      q('keep-picks')!.click();
      await type('what is open?');
      chat.surface.update((n) => n + 1);
      await settle();
      expect(chips()).toEqual(['@jira']);
      expect(q('keep-picks')!.getAttribute('aria-pressed')).toBe('false');
      await press('Enter');
      expect(picked).toEqual([{ question: 'what is open?', picks: ['jira'] }]);
      expect(chips()).toEqual([]);
    });

    it('"Remember for this chat" keeps them until another chat is on screen', async () => {
      await build();
      await pickJira();
      const keep = () => q('keep-picks')!;
      expect(keep().getAttribute('aria-pressed')).toBe('false');
      keep().click();
      await settle();
      expect(keep().getAttribute('aria-pressed')).toBe('true');
      await type('one');
      await press('Enter');
      await type('two');
      await press('Enter');
      expect(picked.map((p) => p.picks)).toEqual([['jira'], ['jira']]);

      chat.surface.update((n) => n + 1);
      await settle();
      expect(chips()).toEqual([]);
      await pickJira();
      expect(keep().getAttribute('aria-pressed')).toBe('false');
    });

    it('comes back with a question that was not answered', async () => {
      await build();
      fixture.componentRef.setInput('preset', { tick: 1, value: 'what?', picks: ['jira'] });
      await settle();
      expect(chips()).toEqual(['@jira']);
      expect(field().value).toBe('what?');
      await press('Enter');
      expect(picked).toEqual([{ question: 'what?', picks: ['jira'] }]);
      // An example question says nothing about sources: it leaves the chips alone.
      await pickJira();
      fixture.componentRef.setInput('preset', { tick: 2, value: 'example?' });
      await settle();
      expect(chips()).toEqual(['@jira']);
    });
  });

  describe('actions', () => {
    it('/calculate asks a calculation, or puts the chip in the box', async () => {
      await build(ALL, { calculateEnabled: true, projectName: 'Prices' });
      chat.projectId.set('p1');
      await send('/bereken the average price');
      expect(calculations).toEqual(['the average price']);
      await type('/calculate');
      await press('Enter');
      expect(q('composer-calculate-pill')).not.toBeNull();
      expect(field().value).toBe('');
      await press('Backspace');
      expect(q('composer-calculate-pill')).toBeNull();
    });

    it('/calculate without a project keeps the text and says what is missing', async () => {
      await build(ALL, { calculateEnabled: true, projectName: null });
      await send('/calculate the average price');
      nothingSent();
      expect(notice()).toContain('First choose a project under the box');
    });

    it('/incognito starts a session and leaves the question in the box, unsent', async () => {
      await build();
      incognito.start.mockImplementation(async () => incognito.starting.set(true));
      await send('/incognito what is my notice period?');
      nothingSent();
      incognito.active.set(true);
      chat.surface.update((n) => n + 1);
      incognito.starting.set(false);
      await settle();
      expect(field().value).toBe('what is my notice period?');
      nothingSent();
    });

    it('/incognito that did not start keeps its prefix, so Enter does not save the question', async () => {
      await build();
      await send('/incognito what is my notice period?');
      expect(field().value).toBe('/incognito what is my notice period?');
      expect(notice()).toContain('Incognito chats are not available');
      nothingSent();
    });

    it('/retry-failed starts the run and says so', async () => {
      await build();
      index.mockResolvedValue({ index: 'started', filesToRetry: 3, status: 202 });
      await type('/retry');
      await press('Enter');
      expect(index).toHaveBeenCalledWith(undefined, { retryFailed: true });
      expect(notice()).toBe('Indexing started: 3 failed files are read again.');
      expect(q('command-announcer')!.textContent).toContain('3 failed files');
      expect(field().value).toBe('');
    });

    it('refuses two actions at once', async () => {
      await build();
      await send('/incognito /help me');
      nothingSent();
      expect(incognito.start).not.toHaveBeenCalled();
      expect(notice()).toContain('one / action at a time');
    });

    it('/help opens a dialog that Escape closes, back to the text field', async () => {
      await build();
      await type('/help');
      await press('Enter');
      await settle();
      const dialog = q('command-help')!;
      expect(dialog.getAttribute('aria-modal')).toBe('true');
      expect(dialog.contains(document.activeElement)).toBe(true);
      expect(dialog.querySelectorAll('li')).toHaveLength(ALL.length);
      expect(dialog.textContent).toContain('also @documenten');
      expect(dialog.textContent).toContain('documents example');
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
      await settle();
      expect(q('command-help')).toBeNull();
      expect(document.activeElement).toBe(field());
      nothingSent();
    });
  });
});
