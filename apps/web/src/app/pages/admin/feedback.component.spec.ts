/**
 * Administration → Answer feedback (#299): the switch, the ratings users shared, and the export
 * that turns them into a question set.
 */

import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { AppSettingsResponse, FeedbackItem } from '@polder-ai/shared-types';

import { CATALOG_FILES } from '../../../testing/i18n-testing';
import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { i18nText } from '../../i18n/i18n-text';
import { LanguageService } from '../../i18n/language.service';
import { AppSettingsError, AppSettingsService } from '../../services/app-settings.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import { FeedbackError, FeedbackService } from '../../services/feedback.service';
import { FeedbackPageComponent } from './feedback.component';

const UP: FeedbackItem = {
  id: 'f-up',
  rating: 'up',
  question: 'How do I request leave?',
  citedTitles: ['Leave policy', 'handbook.md'],
  sources: ['filesystem'],
  createdAt: '2026-12-24T00:00:00.000Z',
};
const DOWN: FeedbackItem = {
  id: 'f-down',
  rating: 'down',
  reason: 'wrong_source',
  question: 'What does the <b>canteen</b> cost?',
  citedTitles: ['Old menu'],
  sources: ['confluence'],
  createdAt: '2026-12-23T00:00:00.000Z',
};

function settings(enabled: boolean, locked = false): AppSettingsResponse {
  return {
    settings: {
      branding: {
        productName: 'Polder AI',
        colors: {
          light: { accent: '#2a7354', secondary: '#7a5810' },
          dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
        },
        mascot: true,
      },
      assistant: { name: 'Berta', gender: 'female' },
      language: 'en',
      projects: { maxFileSizeMb: 25 },
      feedback: { enabled },
    },
    overridden: [],
    locked,
  };
}

describe('FeedbackPageComponent', () => {
  let fixture: ComponentFixture<FeedbackPageComponent>;
  const settingsApi = { get: vi.fn(), update: vi.fn() };
  const api = { shared: vi.fn(), export: vi.fn(), remove: vi.fn() };
  const reload = vi.fn();
  const realCreate = URL.createObjectURL;
  const realRevoke = URL.revokeObjectURL;
  let downloads: Blob[];

  const root = () => fixture.nativeElement as HTMLElement;
  const q = <T extends HTMLElement>(id: string, at: ParentNode = root()) =>
    at.querySelector<T>(`[data-testid="${id}"]`);
  const text = (id: string) => q(id)?.textContent?.trim() ?? null;
  const rows = () => [...root().querySelectorAll<HTMLElement>('[data-testid="feedback-item"]')];
  const box = (row: HTMLElement) => row.querySelector<HTMLInputElement>('input[type="checkbox"]')!;

  async function settle(): Promise<void> {
    for (let i = 0; i < 4; i++) {
      fixture.detectChanges();
      await new Promise((resolve) => setTimeout(resolve));
    }
    fixture.detectChanges();
  }

  async function click(el: HTMLElement | null): Promise<void> {
    el!.click();
    await settle();
  }

  async function render(answer = settings(true), items = [UP, DOWN]): Promise<void> {
    settingsApi.get.mockResolvedValue(answer);
    api.shared.mockResolvedValue({ items, nextCursor: null });
    TestBed.configureTestingModule({
      imports: [FeedbackPageComponent],
      providers: [
        { provide: AppSettingsService, useValue: settingsApi },
        { provide: FeedbackService, useValue: api },
        { provide: CapabilitiesService, useValue: { reload, capabilities: signal({}) } },
      ],
    });
    fixture = TestBed.createComponent(FeedbackPageComponent);
    document.body.append(fixture.nativeElement);
    await settle();
  }

  beforeEach(() => {
    vi.resetAllMocks();
    downloads = [];
    URL.createObjectURL = (blob: Blob) => {
      downloads.push(blob);
      return 'blob:export';
    };
    URL.revokeObjectURL = () => undefined;
  });

  afterEach(() => {
    fixture.destroy();
    URL.createObjectURL = realCreate;
    URL.revokeObjectURL = realRevoke;
  });

  it('asks for no ratings while feedback is off, and turns it on', async () => {
    await render(settings(false));
    expect(text('feedback-state')).toContain('is off');
    expect(api.shared).not.toHaveBeenCalled();
    settingsApi.update.mockResolvedValue(settings(true));
    await click(q('feedback-toggle'));
    expect(settingsApi.update).toHaveBeenCalledWith({ 'feedback.enabled': 'true' });
    expect(text('feedback-state')).toContain('is on');
    // The chat offers the rating buttons from now on.
    expect(reload).toHaveBeenCalledTimes(1);
    expect(rows()).toHaveLength(2);
  });

  it('has no switch when the configuration is locked', async () => {
    await render(settings(true, true));
    expect(q('feedback-toggle')).toBeNull();
    expect(q('feedback-locked')).not.toBeNull();
    expect(rows()).toHaveLength(2);
  });

  it('keeps the state and says why when the change is refused', async () => {
    await render(settings(true));
    settingsApi.update.mockRejectedValue(new AppSettingsError(0, i18nText('errors.network')));
    await click(q('feedback-toggle'));
    expect(text('feedback-state')).toContain('is on');
    expect(text('feedback-switch-error')).not.toBeNull();
    expect(reload).not.toHaveBeenCalled();
  });

  it('shows questions as text, with the rating, the reason and the day', async () => {
    await render();
    const [up, down] = rows();
    expect(up!.textContent).toContain('How do I request leave?');
    expect(up!.querySelector('.meta')?.textContent?.replace(/\s+/g, ' ').trim()).toBe(
      'Helpful · Dec 24, 2026',
    );
    expect(down!.textContent).toContain('<b>canteen</b>');
    expect(down!.querySelector('.meta')?.textContent).toContain('Wrong source');
    expect(down!.querySelector('.titles')?.textContent).toContain('Old menu');
  });

  it('says when nobody shared a rating', async () => {
    await render(settings(true), []);
    expect(q('feedback-empty')).not.toBeNull();
    expect(q('feedback-export')).toBeNull();
  });

  it('exports the chosen ratings: cited titles for a good one, abstain for a bad one', async () => {
    await render();
    const [up, down] = rows();
    await click(box(up!));
    await click(box(down!));
    expect(q<HTMLTextAreaElement>('feedback-expected', up)!.value).toBe(
      'Leave policy\nhandbook.md',
    );
    expect(q<HTMLTextAreaElement>('feedback-expected', down)!.value).toBe('');
    const select = down!.querySelector('select')!;
    select.value = 'abstain';
    select.dispatchEvent(new Event('change'));
    const answer = {
      questions: [
        { id: 'f-up', question: 'x' },
        { id: 'f-down', question: 'y' },
      ],
    };
    api.export.mockResolvedValue(answer);
    await click(q('feedback-export'));
    expect(api.export).toHaveBeenCalledWith({
      items: [
        { id: 'f-up', expected: ['Leave policy', 'handbook.md'] },
        { id: 'f-down', expect: 'abstain' },
      ],
    });
    expect(downloads).toHaveLength(1);
    expect(JSON.parse(await downloads[0]!.text())).toEqual(answer);
    expect(text('feedback-exported')).toBe('Questions exported: 2.');
  });

  it('exports no question without an expected document, and goes to the empty field', async () => {
    await render();
    const down = rows()[1]!;
    await click(box(down));
    expect(q('feedback-expected-error')).toBeNull();
    await click(q('feedback-export'));
    expect(api.export).not.toHaveBeenCalled();
    const field = q<HTMLTextAreaElement>('feedback-expected', down)!;
    expect(document.activeElement).toBe(field);
    expect(field.getAttribute('aria-invalid')).toBe('true');
    field.value = '  Menu 2026 \n\nMenu 2026';
    field.dispatchEvent(new Event('input'));
    await settle();
    expect(q('feedback-expected-error')).toBeNull();
    api.export.mockResolvedValue({ questions: [{ id: 'f-down', question: 'y' }] });
    await click(q('feedback-export'));
    expect(api.export).toHaveBeenCalledWith({ items: [{ id: 'f-down', expected: ['Menu 2026'] }] });
  });

  it('loads the list again when a chosen rating is no longer shared', async () => {
    await render();
    await click(q('feedback-all'));
    const area = q<HTMLTextAreaElement>('feedback-expected', rows()[1])!;
    area.value = 'Menu 2026';
    area.dispatchEvent(new Event('input'));
    api.export.mockRejectedValue(new FeedbackError(400, i18nText('errors.api.invalid_request')));
    api.shared.mockResolvedValue({ items: [DOWN], nextCursor: null });
    await click(q('feedback-export'));
    expect(text('feedback-action-error')).toContain('no longer shared');
    expect(downloads).toEqual([]);
    expect(rows()).toHaveLength(1);
    // What was filled in is still there.
    expect(q<HTMLTextAreaElement>('feedback-expected')!.value).toBe('Menu 2026');
  });

  /** Two pages: UP, then DOWN behind the button. */
  async function renderPages(): Promise<void> {
    await render();
    api.shared.mockImplementation((cursor?: string) =>
      Promise.resolve(
        cursor === 'c-1' ? { items: [DOWN], nextCursor: null } : { items: [UP], nextCursor: 'c-1' },
      ),
    );
    fixture.destroy();
    fixture = TestBed.createComponent(FeedbackPageComponent);
    document.body.append(fixture.nativeElement);
    await settle();
  }

  it.each(['en', 'nl'] as const)('adds older ratings and goes to the first (%s)', async (lang) => {
    await renderPages();
    TestBed.inject(LanguageService).set(lang);
    await settle();
    expect(rows()).toHaveLength(1);
    expect(text('feedback-more')).toBe(CATALOG_FILES[lang].admin['feedback'].list.older);
    await click(q('feedback-more'));
    expect(rows()).toHaveLength(2);
    expect(document.activeElement).toBe(box(rows()[1]));
    expect(q('feedback-more')).toBeNull();
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it('keeps the older ratings and what was filled in there when the list is loaded again', async () => {
    await renderPages();
    await click(q('feedback-more'));
    await click(q('feedback-all'));
    const area = q<HTMLTextAreaElement>('feedback-expected', rows()[1])!;
    area.value = 'Menu 2026';
    area.dispatchEvent(new Event('input'));
    api.export.mockRejectedValue(new FeedbackError(400, i18nText('errors.api.invalid_request')));
    await click(q('feedback-export'));
    expect(rows()).toHaveLength(2);
    expect(q<HTMLTextAreaElement>('feedback-expected', rows()[1])!.value).toBe('Menu 2026');
  });

  it('says why older ratings did not load, and keeps the button', async () => {
    await renderPages();
    api.shared.mockRejectedValue(new FeedbackError(0, i18nText('errors.network')));
    await click(q('feedback-more'));
    expect(text('feedback-more-error')).toContain('could not be loaded');
    expect(rows()).toHaveLength(1);
    expect(q('feedback-more')).not.toBeNull();
  });

  it('loads the older ratings when the last one on the screen is removed', async () => {
    await renderPages();
    api.remove.mockResolvedValue(undefined);
    api.shared.mockResolvedValue({ items: [DOWN], nextCursor: null });
    await click(q('feedback-remove'));
    await click(root().querySelector('.btn-confirm'));
    expect(q('feedback-empty')).toBeNull();
    expect(rows()).toHaveLength(1);
  });

  it('refuses more ratings than one export takes, before it asks the gateway', async () => {
    const many = Array.from({ length: 501 }, (_, i) => ({ ...UP, id: `f-${i}` }));
    await render(settings(true), many);
    await click(q('feedback-all'));
    await click(q('feedback-export'));
    expect(text('feedback-action-error')).toContain('at most 500');
    expect(api.export).not.toHaveBeenCalled();
  });

  it('removes a rating only after a confirmation', async () => {
    await render();
    api.remove.mockResolvedValue(undefined);
    await click(q('feedback-remove'));
    expect(api.remove).not.toHaveBeenCalled();
    await click(root().querySelector('.btn-confirm'));
    expect(api.remove).toHaveBeenCalledWith('f-up');
    expect(rows().map((row) => row.textContent)).toEqual([expect.stringContaining('canteen')]);
  });
});
