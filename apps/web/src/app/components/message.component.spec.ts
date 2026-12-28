/**
 * Unit tests for `MessageComponent`.
 *
 * Verifies role-based rendering and that inline `[N]` markers in assistant
 * content become clickable buttons that emit `citationClick` with the index.
 * Assistant messages are labelled with the assistant's name, and error texts
 * get the product name.
 */

import { ComponentFixture, TestBed } from '@angular/core/testing';

import { LANG_STORAGE_KEY } from '../i18n/i18n.config';
import { LanguageService } from '../i18n/language.service';
import type { ChatMessage } from '../models/chat-message.model';
import { ASSISTANT_NAME } from '../services/assistant.util';
import { MessageComponent } from './message.component';

function makeMsg(
  partial: Partial<ChatMessage> & Pick<ChatMessage, 'role' | 'content'>,
): ChatMessage {
  return {
    id: 'msg-test',
    createdAt: 0,
    ...partial,
  };
}

describe('MessageComponent', () => {
  let fixture: ComponentFixture<MessageComponent>;
  let component: MessageComponent;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [MessageComponent],
    }).compileComponents();
    fixture = TestBed.createComponent(MessageComponent);
    component = fixture.componentInstance;
  });

  it('renders user content as plain text bubble', () => {
    fixture.componentRef.setInput('message', makeMsg({ role: 'user', content: 'hi' }));
    fixture.detectChanges();
    const el: HTMLElement = fixture.nativeElement;
    expect(el.querySelector('[data-testid="msg-user"]')).toBeTruthy();
    expect(el.textContent).toContain('hi');
  });

  it('renders assistant content via markdown component', () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'see [1] and [2]' }),
    );
    fixture.detectChanges();
    const el: HTMLElement = fixture.nativeElement;
    expect(el.querySelector('[data-testid="msg-assistant"]')).toBeTruthy();
    expect(el.querySelector('markdown')).toBeTruthy();
  });

  it('marks an interrupted answer as incomplete but keeps its text', () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'A half answer', interrupted: true }),
    );
    fixture.detectChanges();
    const el: HTMLElement = fixture.nativeElement;
    expect(el.querySelector('[data-testid="msg-assistant"]')).toBeTruthy();
    expect(el.querySelector('[data-testid="msg-interrupted"]')?.textContent).toContain(
      'Answer incomplete',
    );
  });

  it('shows no incomplete footer for a complete answer, and "Cancelled" wins over it', () => {
    fixture.componentRef.setInput('message', makeMsg({ role: 'assistant', content: 'Done.' }));
    fixture.detectChanges();
    const el: HTMLElement = fixture.nativeElement;
    expect(el.querySelector('[data-testid="msg-interrupted"]')).toBeNull();

    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'half', interrupted: true, cancelled: true }),
    );
    fixture.detectChanges();
    expect(el.querySelector('[data-testid="msg-cancelled"]')).toBeTruthy();
    expect(el.querySelector('[data-testid="msg-interrupted"]')).toBeNull();
  });

  describe('chunks of its own', () => {
    const el = () => fixture.nativeElement as HTMLElement;
    const stored = { threadId: 't1', messageId: 'a1' };

    async function show(message: Partial<ChatMessage>, feedback = true): Promise<void> {
      fixture.componentRef.setInput('feedback', feedback);
      fixture.componentRef.setInput(
        'message',
        makeMsg({ role: 'assistant', content: 'Done.', ...message }),
      );
      fixture.detectChanges();
      // The controls load with a dynamic import: wait long enough to see them come.
      await new Promise((resolve) => setTimeout(resolve, 50));
      fixture.detectChanges();
    }

    it('offers the rating of a stored answer (#299)', async () => {
      await show({ stored });
      await vi.waitFor(() => {
        fixture.detectChanges();
        expect(el().querySelector('pl-answer-feedback')).not.toBeNull();
      });
      // The same message, now with feedback turned off.
      await show({ stored }, false);
      expect(el().querySelector('pl-answer-feedback')).toBeNull();
    });

    it('offers to take back a shared rating while feedback is off, and stays to say so', async () => {
      await import('./answer-feedback/answer-feedback.component');
      const controls = () => el().querySelector('pl-answer-feedback');
      await show({ stored, feedback: { rating: 'up', shared: false } }, false);
      expect(controls()).toBeNull();
      await show({ stored, feedback: { rating: 'up', shared: true } }, false);
      expect(controls()!.querySelector('[data-testid="feedback-take-back"]')).not.toBeNull();
      expect(controls()!.querySelector('[data-testid="feedback-up"]')).toBeNull();
      const before = controls();
      await show({ stored }, false);
      expect(controls()).toBe(before);
      expect(before!.querySelector('button')).toBeNull();
    });

    it.each([
      ['that is not stored (incognito)', {}],
      ['that is still streaming', { stored, streaming: true }],
      ['that was canceled', { stored, cancelled: true }],
      ['that was interrupted', { stored, interrupted: true }],
    ])('offers no rating of an answer %s', async (_name, message) => {
      // The chunk is there: only the message can be the reason.
      await import('./answer-feedback/answer-feedback.component');
      await show(message);
      expect(el().querySelector('pl-answer-feedback')).toBeNull();
    });
  });

  it('names the picked sources of a question, and none for an ordinary one (#480)', () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'user', content: 'hi', ask: { picks: ['jira', 'filesystem'] } }),
    );
    fixture.detectChanges();
    const el: HTMLElement = fixture.nativeElement;
    const picks = () => el.querySelector('[data-testid="msg-picks"]')?.textContent?.trim();
    expect(picks()).toBe('Picked sources: Jira and Documents');
    fixture.componentRef.setInput('message', makeMsg({ role: 'user', content: 'hi' }));
    fixture.detectChanges();
    expect(picks()).toBeUndefined();
  });

  it.each([undefined, 'no_results' as const])(
    'shows the filter of the question under the answer (#479), answer code %s',
    (answerCode) => {
      fixture.componentRef.setInput(
        'message',
        makeMsg({
          role: 'assistant',
          content: 'x',
          ...(answerCode ? { answerCode } : {}),
          questionFilters: [
            {
              source: 'filesystem',
              applied: true,
              dateFrom: '2024-01-01',
              dateTo: '2024-12-31',
              fileTypes: ['pdf'],
            },
          ],
        }),
      );
      fixture.detectChanges();
      const el: HTMLElement = fixture.nativeElement;
      expect(el.querySelector('[data-testid="msg-filter"]')?.textContent).toBe(
        'Documents: only PDF files from 2024',
      );
    },
  );

  describe('configured names', () => {
    const authorSelector = '[data-testid="msg-author"]';

    afterEach(() => localStorage.removeItem(LANG_STORAGE_KEY));

    async function render(lang: 'en' | 'nl', message: ChatMessage): Promise<HTMLElement> {
      TestBed.inject(LanguageService).set(lang);
      fixture.componentRef.setInput('message', message);
      fixture.detectChanges();
      await fixture.whenStable();
      fixture.detectChanges();
      return fixture.nativeElement as HTMLElement;
    }

    it.each([
      ['en', "Anne-Marie O'Neil Jr."],
      ['en', '<b>x</b>'],
      ['nl', "Anne-Marie O'Neil Jr."],
      ['nl', '<b>x</b>'],
    ] as const)('labels an answer in %s with the name %s', async (lang, name) => {
      TestBed.inject(ASSISTANT_NAME).set(name);
      const el = await render(lang, makeMsg({ role: 'assistant', content: 'Yes.' }));
      expect(el.querySelector(authorSelector)?.textContent).toBe(name);
      expect(el.querySelector('b')).toBeNull();
    });

    it.each(['en', 'nl'] as const)('has no label in %s while the name is unknown', async (lang) => {
      const el = await render(lang, makeMsg({ role: 'assistant', content: 'Yes.' }));
      expect(el.querySelector(authorSelector)).toBeNull();
    });

    it('has no label on a user message', async () => {
      TestBed.inject(ASSISTANT_NAME).set('Fien');
      const el = await render('en', makeMsg({ role: 'user', content: 'hi' }));
      expect(el.querySelector(authorSelector)).toBeNull();
      expect(el.textContent).not.toContain('Fien');
    });
  });

  describe('fixed gateway answers', () => {
    const fixedSelector = '[data-testid="msg-fixed-answer"]';

    function render(partial: Partial<ChatMessage>): HTMLElement | null {
      fixture.componentRef.setInput(
        'message',
        makeMsg({ role: 'assistant', content: 'Gateway text.', ...partial }),
      );
      fixture.detectChanges();
      return (fixture.nativeElement as HTMLElement).querySelector(fixedSelector);
    }

    it('shows the web text for no_results', () => {
      expect(render({ answerCode: 'no_results' })?.textContent?.trim()).toBe(
        'No relevant information was found in the connected sources. Try rephrasing your question.',
      );
    });

    it.each([
      [
        'en',
        'Could not use Files, Jira, and the files of this chat. The answer may be there: try again later.',
      ],
      [
        'nl',
        'Kon Bestanden, Jira en de bestanden van deze chat niet gebruiken. Het antwoord staat daar misschien: probeer het later opnieuw.',
      ],
    ] as const)('names the sources that could not be used in %s (#537)', async (lang, text) => {
      const line = () =>
        (fixture.nativeElement as HTMLElement).querySelector('[data-testid="msg-missing"]');
      TestBed.inject(LanguageService).set(lang);
      const missingSources = ['filesystem', 'jira', 'conversation'];
      render({ answerCode: 'no_results', missingSources });
      await fixture.whenStable();
      fixture.detectChanges();
      expect(line()?.textContent).toBe(text);
      // Any other answer names them in its own text.
      render({ missingSources });
      expect(line()).toBeNull();
      localStorage.removeItem(LANG_STORAGE_KEY);
    });

    it('names the assistant in the identity answer once the name is known', () => {
      TestBed.inject(ASSISTANT_NAME).set('Fien');
      const el = render({ answerCode: 'identity' });
      expect(el?.textContent?.trim()).toBe(
        'My name is Fien. I answer questions from your documents and cite the source.',
      );
      expect((fixture.nativeElement as HTMLElement).querySelector('markdown')).toBeNull();
    });

    it('shows the name as text, never as markup', () => {
      TestBed.inject(ASSISTANT_NAME).set('<b>Fien</b>');
      const el = render({ answerCode: 'identity' });
      expect(el?.querySelector('b')).toBeNull();
      expect(el?.textContent).toContain('<b>Fien</b>');
    });

    it('shows the gateway text for identity while the name is unknown', () => {
      const el = render({
        answerCode: 'identity',
        content: 'My name is Berta. I answer questions from your documents and cite the source.',
      });
      expect(el?.textContent?.trim()).toBe(
        'My name is Berta. I answer questions from your documents and cite the source.',
      );
    });
  });

  describe('uncited answers (issue #26)', () => {
    const uncitedSelector = '[data-testid="msg-uncited"]';

    it('shows a note under an answer that could not be linked to a source', () => {
      fixture.componentRef.setInput(
        'message',
        makeMsg({ role: 'assistant', content: 'An unsourced answer.', uncited: true }),
      );
      fixture.detectChanges();
      const note = (fixture.nativeElement as HTMLElement).querySelector(uncitedSelector);
      expect(note?.getAttribute('role')).toBe('note');
      expect(note?.textContent).toContain('could not be linked to a source');
      // The answer itself still renders.
      expect((fixture.nativeElement as HTMLElement).querySelector('markdown')).toBeTruthy();
    });

    it.each([
      ['a cited answer', {}],
      ['an answer that is still streaming', { uncited: true, streaming: true }],
      ['a fixed gateway answer', { uncited: true, answerCode: 'no_results' as const }],
      ['an interrupted answer', { uncited: true, interrupted: true }],
      ['a cancelled answer', { uncited: true, cancelled: true }],
    ])('shows no note for %s', (_label, flags) => {
      fixture.componentRef.setInput(
        'message',
        makeMsg({ role: 'assistant', content: 'Some answer.', ...flags }),
      );
      fixture.detectChanges();
      expect((fixture.nativeElement as HTMLElement).querySelector(uncitedSelector)).toBeNull();
    });
  });

  it('rewrites legacy [N] markers into clickable citation chips with aria-label', () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'Per [1] and [3], yes.' }),
    );
    const html = component.renderedContent();
    expect(html).toContain('class="pl-citation-marker"');
    expect(html).toContain('href="#cite-idx-1"');
    expect(html).toContain('href="#cite-idx-3"');
    expect(html).toContain('aria-label="Source 1"');
    expect(html).toContain('aria-label="Source 3"');
  });

  it('rewrites snippet-id markers into numbered chips carrying the id in the href', () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({
        role: 'assistant',
        content: 'PHY is unkeyed [fs-2-19], see also [jira-AINF-385-0] and again [fs-2-19].',
      }),
    );
    const html = component.renderedContent();
    // Numbered by order of first appearance; repeat markers reuse the number.
    expect(html).toContain('href="#cite-id-fs-2-19"');
    expect(html).toContain('href="#cite-id-jira-AINF-385-0"');
    expect(html).toContain('aria-label="Source 1"');
    expect(html).toContain('aria-label="Source 2"');
    expect(html).not.toContain('aria-label="Source 3"');
    expect(html).not.toContain('[fs-2-19]');
  });

  it('citation chips survive the DomSanitizer in the rendered DOM', async () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'See [fs-2-19] for details.', streaming: false }),
    );
    // MarkdownComponent renders synchronously during change detection.
    fixture.detectChanges();
    const chip = fixture.nativeElement.querySelector(
      'markdown a.pl-citation-marker',
    ) as HTMLAnchorElement | null;
    expect(chip, 'anchor chip must survive sanitization').toBeTruthy();
    expect(chip!.getAttribute('href')).toBe('#cite-id-fs-2-19');
    expect(chip!.textContent).toBe('1');
  });

  it('leaves brackets that are not snippet ids untouched', () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'See [note], [fs-verify] and [Stage-1] items.' }),
    );
    const html = component.renderedContent();
    expect(html).toContain('[note]');
    expect(html).toContain('[fs-verify]');
    expect(html).toContain('[Stage-1]');
    expect(html).not.toContain('pl-citation-marker');
  });

  it('takes any agent prefix as a snippet id, but chips only delivered snippets', () => {
    // While streaming every id-shaped marker may become a chip (isSnippetId).
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'See [wiki-7] and [stage-1].', streaming: true }),
    );
    expect(component.renderedContent()).toContain('#cite-id-wiki-7');
    // Once the snippets arrived, an id without a snippet stays literal text.
    fixture.componentRef.setInput(
      'message',
      makeMsg({
        role: 'assistant',
        content: 'See [wiki-7] and [stage-1].',
        snippets: [
          {
            id: 'wiki-7',
            source: 'confluence',
            title: 't',
            url: 'https://wiki.example.test/7',
            score: 1,
            text: 'x',
            metadata: {},
          },
        ],
      }),
    );
    const html = component.renderedContent();
    expect(html).toContain('#cite-id-wiki-7');
    expect(html).toContain('[stage-1]');
  });

  it('emits citationClick with the snippet id on id-marker click', () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'See [fs-2-19].' }),
    );
    fixture.detectChanges();
    const emitted: unknown[] = [];
    component.citationClick.subscribe((ref) => emitted.push(ref));

    const fakeChip = document.createElement('a');
    fakeChip.className = 'pl-citation-marker';
    fakeChip.setAttribute('href', '#cite-id-fs-2-19');
    const event = new MouseEvent('click', { cancelable: true });
    Object.defineProperty(event, 'target', { value: fakeChip });
    component.onHostClick(event);
    expect(emitted).toEqual([{ id: 'fs-2-19' }]);
    expect(event.defaultPrevented).toBe(true);
  });

  it('emits citationClick with the parsed index on legacy marker click', () => {
    fixture.componentRef.setInput('message', makeMsg({ role: 'assistant', content: 'See [7].' }));
    fixture.detectChanges();
    const emitted: unknown[] = [];
    component.citationClick.subscribe((ref) => emitted.push(ref));

    const fakeChip = document.createElement('a');
    fakeChip.className = 'pl-citation-marker';
    fakeChip.setAttribute('href', '#cite-idx-7');
    const event = new MouseEvent('click', { cancelable: true });
    Object.defineProperty(event, 'target', { value: fakeChip });
    component.onHostClick(event);
    expect(emitted).toEqual([{ index: 7 }]);
  });

  it('shows the sources list only when snippets arrived and streaming ended', () => {
    const snippet = {
      id: 'fs-2-19',
      source: 'filesystem' as const,
      title: 'bap.pdf',
      url: 'file:///X:/share/docs/plan.pdf',
      score: 0.65,
      text: 'PHY access paths are unkeyed…',
      metadata: { path: 'X:\\share\\docs\\plan.pdf' }, // hygiene: allow
    };
    fixture.componentRef.setInput(
      'message',
      makeMsg({
        role: 'assistant',
        content: 'Zie [fs-2-19].',
        streaming: true,
        snippets: [snippet],
      }),
    );
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[data-testid="sources-list"]')).toBeNull();

    fixture.componentRef.setInput(
      'message',
      makeMsg({
        role: 'assistant',
        content: 'Zie [fs-2-19].',
        streaming: false,
        snippets: [snippet],
      }),
    );
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[data-testid="sources-list"]')).toBeTruthy();
  });
});
