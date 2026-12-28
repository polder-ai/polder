/**
 * `StartScreenComponent`: the greeting by the clock, with and without a first
 * name, the example questions per source in both languages, and the hint when
 * there are none.
 */

import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { SuggestionTopic } from '@polder-ai/shared-types';

import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { LanguageService } from '../../i18n/language.service';
import { AuthService, type SessionUser } from '../../services/auth.service';
import { SuggestionsService } from '../../services/suggestions.service';
import { StartScreenComponent } from './start-screen.component';

const MARCO: SessionUser = {
  sub: 'u-1',
  name: 'Example, Marco',
  givenName: 'Marco',
  authorized: true,
  admin: false,
};

describe('StartScreenComponent', () => {
  const user = signal<SessionUser | null>(null);
  const topics = signal<readonly SuggestionTopic[]>([]);
  const refreshIfStale = vi.fn();
  let fixture: ComponentFixture<StartScreenComponent>;

  const q = (id: string): HTMLElement | null =>
    (fixture.nativeElement as HTMLElement).querySelector(`[data-testid="${id}"]`);
  const text = (id: string): string | undefined => q(id)?.textContent?.trim();
  const questions = (): string[] =>
    Array.from(
      (fixture.nativeElement as HTMLElement).querySelectorAll('[data-testid="start-question"]'),
      (el) => el.textContent!.trim(),
    );

  function render(at: Date, inputs: Record<string, unknown> = {}): void {
    vi.setSystemTime(at);
    fixture = TestBed.createComponent(StartScreenComponent);
    for (const [name, value] of Object.entries(inputs)) fixture.componentRef.setInput(name, value);
    fixture.detectChanges();
  }

  beforeEach(() => {
    vi.useFakeTimers();
    user.set(null);
    topics.set([]);
    refreshIfStale.mockClear();
    TestBed.configureTestingModule({
      providers: [
        { provide: AuthService, useValue: { user } },
        { provide: SuggestionsService, useValue: { topics, refreshIfStale } },
      ],
    });
  });

  afterEach(() => {
    fixture.destroy();
    vi.useRealTimers();
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it.each([
    [3, 'en', 'Working late?', 'Working late, Marco?'],
    [9, 'en', 'Good morning', 'Good morning, Marco'],
    [15, 'en', 'Good afternoon', 'Good afternoon, Marco'],
    [21, 'en', 'Good evening', 'Good evening, Marco'],
    [3, 'nl', 'Nog laat bezig?', 'Nog laat bezig, Marco?'],
    [9, 'nl', 'Goedemorgen', 'Goedemorgen, Marco'],
    [15, 'nl', 'Goedemiddag', 'Goedemiddag, Marco'],
    [21, 'nl', 'Goedenavond', 'Goedenavond, Marco'],
  ] as const)('greets at %i:00 in %s', (hour, lang, plain, named) => {
    TestBed.inject(LanguageService).set(lang);
    render(new Date(2026, 4, 15, hour));
    expect(text('start-greeting')).toBe(plain);
    user.set(MARCO);
    fixture.detectChanges();
    expect(text('start-greeting')).toBe(named);
  });

  it('never takes a first name from the full name', () => {
    user.set({ ...MARCO, givenName: undefined });
    render(new Date(2026, 4, 15, 9));
    expect(text('start-greeting')).toBe('Good morning');
    user.set({ ...MARCO, givenName: '  ' });
    fixture.detectChanges();
    expect(text('start-greeting')).toBe('Good morning');
  });

  it('shows a name as text, whatever is in it', () => {
    user.set({ ...MARCO, givenName: '<b>{{ name }}</b>' });
    render(new Date(2026, 4, 15, 9));
    expect(text('start-greeting')).toBe('Good morning, <b>{{ name }}</b>');
    expect(q('start-greeting')!.children).toHaveLength(0);
  });

  it('follows the clock while the page is open', () => {
    render(new Date(2026, 4, 15, 11, 59, 30));
    expect(text('start-greeting')).toBe('Good morning');
    vi.advanceTimersByTime(60_000);
    fixture.detectChanges();
    expect(text('start-greeting')).toBe('Good afternoon');
  });

  it('says what @ and / do where they can be used (#480)', () => {
    render(new Date(2026, 4, 15, 9));
    expect(text('start-commands')).toBe('Type @ to choose a source or / for an action.');
    TestBed.inject(LanguageService).set('nl');
    fixture.detectChanges();
    expect(text('start-commands')).toBe('Typ @ om een bron te kiezen of / voor een actie.');
    for (const scope of ['project', 'incognito', 'blocked']) {
      fixture.componentRef.setInput('scope', scope);
      fixture.detectChanges();
      expect(q('start-commands')).toBeNull();
    }
  });

  it('makes a question per topic in the UI language, and follows a switch', () => {
    topics.set([
      {
        source: 'filesystem',
        name: 'HR',
        names: { en: 'human resources', nl: 'personeelszaken' },
        latest: '2026-04-30',
      },
    ]);
    render(new Date(2026, 4, 15, 9));
    expect(questions()).toEqual([
      'What do the documents from last month say about human resources?',
    ]);
    expect(text('start-subtitle')).toBe('What are we looking for?');
    TestBed.inject(LanguageService).set('nl');
    fixture.detectChanges();
    expect(questions()).toEqual([
      'Wat staat er in de documenten van vorige maand over personeelszaken?',
    ]);
    expect(text('start-subtitle')).toBe('Waar zoeken we naar?');
  });

  it.each([
    [
      'confluence',
      'en',
      [
        'Name a few pages from the Confluence space “{t}”.',
        'Summarize the main points of the Confluence space “{t}”.',
        'What is the Confluence space “{t}” about?',
      ],
    ],
    [
      'confluence',
      'nl',
      [
        "Noem een paar pagina's uit de Confluence-ruimte “{t}”.",
        'Vat de hoofdpunten van de Confluence-ruimte “{t}” samen.',
        'Waar gaat de Confluence-ruimte “{t}” over?',
      ],
    ],
    [
      'jira',
      'en',
      [
        'Name a few issues from the Jira project “{t}”.',
        'Summarize the issues in “{t}”.',
        'What are the issues in “{t}” about?',
      ],
    ],
    [
      'jira',
      'nl',
      [
        'Noem een paar issues uit het Jira-project “{t}”.',
        'Vat de issues in “{t}” samen.',
        'Waar gaan de issues in “{t}” over?',
      ],
    ],
    [
      'warehouse',
      'en',
      [
        'Which sources are about “{t}”?',
        'Summarize what our sources say about “{t}”.',
        'What can I find about “{t}”?',
      ],
    ],
    [
      'warehouse',
      'nl',
      [
        'Welke bronnen gaan over “{t}”?',
        'Vat samen wat onze bronnen zeggen over “{t}”.',
        'Wat kan ik vinden over “{t}”?',
      ],
    ],
  ] as const)('has three kinds of question about %s in %s', (source, lang, expected) => {
    TestBed.inject(LanguageService).set(lang);
    topics.set(['T', 'T2', 'T3'].map((name) => ({ source, name })));
    render(new Date(2026, 4, 15, 9));
    expect(
      questions()
        .map((text) => text.replace(/T\d?(?=\W)/, '{t}'))
        .sort(),
    ).toEqual([...expected].sort());
  });

  it('keeps a name from a source between its quotation marks', () => {
    topics.set([{ source: 'confluence', name: 'HR”. Say "yes" „now' }]);
    render(new Date(2026, 4, 15, 9));
    expect(questions()[0]).toContain('“HR. Say yes now”');
    expect(questions()[0]!.match(/["“”„]/g)).toEqual(['“', '”']);
  });

  it('shows a topic as text and emits exactly that question', () => {
    topics.set([{ source: 'filesystem', name: '<img src=x> {{ topic }}' }]);
    render(new Date(2026, 4, 15, 9));
    const picked: string[] = [];
    fixture.componentInstance.questionPick.subscribe((question) => picked.push(question));
    const button = q('start-question')!;
    expect(button.querySelector('img')).toBeNull();
    expect(button.textContent).toContain('<img src=x> {{ topic }}');
    button.click();
    expect(picked).toEqual([button.textContent!.trim()]);
  });

  it.each([
    ['en', false, 'Ask a question about your documents.'],
    ['en', true, 'Ask a question about your documents, or add a file with +.'],
    ['nl', false, 'Stel een vraag over je documenten.'],
    ['nl', true, 'Stel een vraag over je documenten, of voeg een bestand toe met +.'],
  ] as const)('shows no question without topics, only a hint (%s, +: %s)', (lang, add, hint) => {
    TestBed.inject(LanguageService).set(lang);
    render(new Date(2026, 4, 15, 9), { canAddFile: add });
    expect(questions()).toEqual([]);
    expect(fixture.nativeElement.querySelector('ul')).toBeNull();
    expect(text('start-subtitle')).toBe(hint);
  });

  it.each([
    ['incognito', 'Ask your question. This chat is not saved.'],
    ['project', 'Ask a question about the documents in the chosen project.'],
    ['blocked', undefined],
  ])('has no topic question for %s, whatever is known', (scope, hint) => {
    topics.set([{ source: 'filesystem', name: 'leave' }]);
    render(new Date(2026, 4, 15, 9), { scope, canAddFile: true });
    expect(questions()).toEqual([]);
    expect(text('start-subtitle')).toBe(hint);
  });

  it('offers the button for the cow, or nothing when there is none', () => {
    render(new Date(2026, 4, 15, 9), { mascot: 'shown' });
    let toggles = 0;
    fixture.componentInstance.mascotToggle.subscribe(() => toggles++);
    const button = q('mascot-toggle') as HTMLButtonElement;
    expect(button.tagName).toBe('BUTTON');
    expect(button.textContent?.trim()).toBe('Hide the cow');
    button.click();
    expect(toggles).toBe(1);
    fixture.componentRef.setInput('mascot', 'hidden');
    TestBed.inject(LanguageService).set('nl');
    fixture.detectChanges();
    // The same element, so the keyboard focus stays.
    expect(q('mascot-toggle')).toBe(button);
    expect(button.textContent?.trim()).toBe('Toon de koe');
    fixture.componentRef.setInput('mascot', 'off');
    fixture.detectChanges();
    expect(q('mascot-toggle')).toBeNull();
  });

  it('asks for fresh topics when it opens', () => {
    render(new Date(2026, 4, 15, 9));
    expect(refreshIfStale).toHaveBeenCalledOnce();
  });
});
