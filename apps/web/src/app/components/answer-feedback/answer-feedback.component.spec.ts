/**
 * Rating an answer (#299). Above all: a rating never shares anything, sharing takes a second,
 * explicit step that shows what is shared, and an answer without a preview offers no such step.
 */

import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { FeedbackPreview, MessageFeedback } from '@polder-ai/shared-types';

import { environment } from '../../../environments/environment';
import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { LanguageService } from '../../i18n/language.service';
import { ChatService } from '../../services/chat.service';
import { AnswerFeedbackComponent } from './answer-feedback.component';

const URL = `${environment.apiBaseUrl}/api/threads/t%2F1/messages/m1/feedback`;
const PREVIEW: FeedbackPreview = {
  question: 'How do I request <b>leave</b>?',
  citedTitles: ['Leave policy', 'handbook.md'],
};

describe('AnswerFeedbackComponent', () => {
  const realFetch = globalThis.fetch;
  let fixture: ComponentFixture<AnswerFeedbackComponent>;
  let calls: { method: string; url: string; body: unknown }[];
  /** What the gateway says about sharing this answer; null: it cannot be shared. */
  let preview: FeedbackPreview | null;
  let failWith: number | null;

  const root = () => fixture.nativeElement as HTMLElement;
  const q = (id: string) => root().querySelector<HTMLElement>(`[data-testid="${id}"]`);
  const text = (id: string) => q(id)?.textContent?.trim() ?? null;
  const pressed = () =>
    [...root().querySelectorAll('[aria-pressed="true"]')].map((el) =>
      el.getAttribute('data-testid'),
    );

  async function click(id: string): Promise<void> {
    q(id)!.focus();
    q(id)!.click();
    for (let i = 0; i < 3; i++) {
      await new Promise((resolve) => setTimeout(resolve));
      fixture.detectChanges();
    }
  }

  function render(feedback: MessageFeedback | null = null): void {
    fixture.componentRef.setInput('answer', { threadId: 't/1', messageId: 'm1' });
    fixture.componentRef.setInput('feedback', feedback);
    fixture.detectChanges();
  }

  beforeEach(() => {
    calls = [];
    preview = PREVIEW;
    failWith = null;
    globalThis.fetch = (async (url: string, init: RequestInit = {}) => {
      const body = init.body ? (JSON.parse(init.body as string) as object) : undefined;
      calls.push({ method: init.method!, url, body });
      if (failWith !== null) {
        return new Response(JSON.stringify({ code: 'feedback_message_not_found' }), {
          status: failWith,
        });
      }
      return init.method === 'DELETE'
        ? new Response(null, { status: 204 })
        : new Response(JSON.stringify({ ...body, ...(preview ? { preview } : {}) }));
    }) as typeof fetch;
    TestBed.configureTestingModule({
      imports: [AnswerFeedbackComponent],
      providers: [
        {
          provide: ChatService,
          useValue: {
            incognito: signal(false),
            recordFeedback: (id: string, feedback: MessageFeedback | null) => {
              expect(id).toBe('m1');
              fixture.componentRef.setInput('feedback', feedback);
            },
          },
        },
      ],
    });
    fixture = TestBed.createComponent(AnswerFeedbackComponent);
    document.body.append(fixture.nativeElement);
  });

  afterEach(() => {
    globalThis.fetch = realFetch;
    fixture.destroy();
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it('stores a rating without sharing it, and says that it is private', async () => {
    render();
    expect(text('feedback-status')).toBe('');
    expect(q('feedback-share')).toBeNull();
    await click('feedback-up');
    expect(calls).toEqual([{ method: 'PUT', url: URL, body: { rating: 'up', shared: false } }]);
    expect(pressed()).toEqual(['feedback-up']);
    expect(text('feedback-status')).toBe('Only you can see this rating.');
    expect(q('feedback-reason-wrong')).toBeNull();
  });

  it('asks for a reason after "not helpful" only, and takes it back', async () => {
    render();
    await click('feedback-down');
    await click('feedback-reason-wrong_source');
    expect(calls.at(-1)!.body).toEqual({ rating: 'down', reason: 'wrong_source', shared: false });
    expect(pressed()).toEqual(['feedback-down', 'feedback-reason-wrong_source']);
    await click('feedback-reason-wrong_source');
    expect(calls.at(-1)!.body).toEqual({ rating: 'down', shared: false });
    await click('feedback-up');
    expect(calls.at(-1)!.body).toEqual({ rating: 'up', shared: false });
  });

  it('removes the rating with a second press, and keeps the focus there', async () => {
    render({ rating: 'up', shared: true, preview: PREVIEW });
    await click('feedback-up');
    expect(calls).toEqual([{ method: 'DELETE', url: URL, body: undefined }]);
    expect(pressed()).toEqual([]);
    expect(text('feedback-status')).toBe('Rating removed.');
    expect(document.activeElement).toBe(q('feedback-up'));
  });

  it.each([
    ['en', 'Take back', 'Rating removed.'],
    ['nl', 'Intrekken', 'Beoordeling verwijderd.'],
  ] as const)(
    'offers only to take a shared rating back while ratings are off (%s)',
    async (lang, label, removed) => {
      TestBed.inject(LanguageService).set(lang);
      fixture.componentRef.setInput('offered', false);
      render({ rating: 'down', reason: 'wrong', shared: true });
      await fixture.whenStable();
      fixture.detectChanges();
      const buttons = [...root().querySelectorAll('button')];
      expect(buttons.map((b) => b.textContent?.trim())).toEqual([label]);
      expect(buttons[0]!.getAttribute('aria-describedby')).toBe(q('feedback-status')!.id);

      await click('feedback-take-back');
      expect(calls).toEqual([{ method: 'DELETE', url: URL, body: undefined }]);
      expect(text('feedback-status')).toBe(removed);
      expect(root().querySelector('button')).toBeNull();
      expect(document.activeElement).toBe(q('feedback-status'));
    },
  );

  it('keeps the button when taking back fails, and shows no private rating while off', async () => {
    fixture.componentRef.setInput('offered', false);
    failWith = 500;
    render({ rating: 'up', shared: true });
    await click('feedback-take-back');
    expect(q('feedback-error')).not.toBeNull();
    expect(q('feedback-take-back')).not.toBeNull();

    render({ rating: 'up', shared: false });
    expect(root().querySelector('button')).toBeNull();
    expect(text('feedback-status')).toBe('');
  });

  it('shares only after showing exactly what is shared', async () => {
    render();
    await click('feedback-down');
    await click('feedback-reason-incomplete');
    await click('feedback-share');
    // Opening the panel sends nothing.
    expect(calls).toHaveLength(2);
    expect(document.activeElement).toBe(q('feedback-panel'));
    // To the letter: also no white space of the template, which this element would show.
    expect(q('feedback-preview-question')!.textContent).toBe(PREVIEW.question);
    expect(
      [...root().querySelectorAll('[data-testid="feedback-preview-title"]')].map((el) =>
        el.textContent?.trim(),
      ),
    ).toEqual(PREVIEW.citedTitles);
    await click('feedback-share-confirm');
    expect(calls.at(-1)!.body).toEqual({ rating: 'down', reason: 'incomplete', shared: true });
    expect(q('feedback-panel')).toBeNull();
    expect(text('feedback-status')).toBe('Shared with the administrators, without your name.');
    expect(document.activeElement).toBe(q('feedback-share'));

    await click('feedback-share');
    expect(calls.at(-1)!.body).toEqual({ rating: 'down', reason: 'incomplete', shared: false });
    expect(q('feedback-panel')).toBeNull();
    expect(text('feedback-status')).toBe('Only you can see this rating.');
  });

  it('sends nothing when the panel is canceled, also with Escape', async () => {
    render({ rating: 'up', shared: false, preview: PREVIEW });
    await click('feedback-share');
    await click('feedback-share-cancel');
    expect(q('feedback-panel')).toBeNull();
    await click('feedback-share');
    q('feedback-panel')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    await click('feedback-status');
    expect(q('feedback-panel')).toBeNull();
    expect(document.activeElement).toBe(q('feedback-share'));
    expect(calls).toEqual([]);
  });

  it('offers no sharing without a preview, and says why (also in Dutch)', async () => {
    preview = null;
    render();
    await click('feedback-up');
    expect(q('feedback-share')).toBeNull();
    expect(text('feedback-status')).toContain('This answer cannot be shared');
    TestBed.inject(LanguageService).set('nl');
    fixture.detectChanges();
    expect(text('feedback-status')).toContain('Dit antwoord kan niet worden gedeeld');
  });

  it('keeps what was stored when a change fails, and says so', async () => {
    render({ rating: 'up', shared: false, preview: PREVIEW });
    await click('feedback-share');
    failWith = 404;
    await click('feedback-share-confirm');
    expect(pressed()).toEqual(['feedback-up']);
    expect(q('feedback-panel')).not.toBeNull();
    expect(text('feedback-status')).toBe('Only you can see this rating.');
    expect(text('feedback-error')).toBe('This answer no longer exists, so it cannot be rated.');
  });
});
