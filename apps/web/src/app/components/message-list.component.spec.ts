/**
 * Unit tests for `MessageListComponent`'s onboarding: the empty chat shows the
 * example prompts in the active language, a pick emits the translated text, and
 * the title names the assistant once its name is known.
 */

import { ComponentFixture, TestBed } from '@angular/core/testing';

import { TRANSLATIONS } from '../../testing/i18n-testing';
import { LANG_STORAGE_KEY } from '../i18n/i18n.config';
import { LanguageService } from '../i18n/language.service';
import { ASSISTANT_NAME } from '../services/assistant.util';
import { MessageListComponent } from './message-list.component';

describe('MessageListComponent onboarding', () => {
  let fixture: ComponentFixture<MessageListComponent>;

  beforeEach(() => {
    TestBed.configureTestingModule({ imports: [MessageListComponent] });
    fixture = TestBed.createComponent(MessageListComponent);
    fixture.componentRef.setInput('messages', []);
    fixture.detectChanges();
  });

  afterEach(() => localStorage.removeItem(LANG_STORAGE_KEY));

  it.each([
    ['en', null, 'Ask your first question'],
    ['en', "Anne-Marie O'Neil Jr.", "Ask Anne-Marie O'Neil Jr. your first question"],
    ['en', '<b>x</b>', 'Ask <b>x</b> your first question'],
    ['nl', null, 'Stel je eerste vraag'],
    ['nl', "Anne-Marie O'Neil Jr.", "Stel Anne-Marie O'Neil Jr. je eerste vraag"],
    ['nl', '<b>x</b>', 'Stel <b>x</b> je eerste vraag'],
  ] as const)('titles the empty chat in %s with the name %s', async (lang, name, title) => {
    TestBed.inject(LanguageService).set(lang);
    TestBed.inject(ASSISTANT_NAME).set(name);
    await fixture.whenStable();
    fixture.detectChanges();
    const heading = (fixture.nativeElement as HTMLElement).querySelector('.empty-title')!;
    expect(heading.textContent?.trim()).toBe(title);
    expect(heading.querySelector('b')).toBeNull();
  });

  it('shows the title and one chip per example prompt', () => {
    const root = fixture.nativeElement as HTMLElement;
    expect(root.querySelector('.empty-title')?.textContent?.trim()).toBe('Ask your first question');
    expect(root.querySelectorAll('.prompt-chip').length).toBe(4);
    expect(root.querySelector('.prompt-chips')?.getAttribute('aria-label')).toBe(
      'Example questions',
    );
  });

  it('emits the translated prompt text when a chip is picked', () => {
    const picked: string[] = [];
    fixture.componentInstance.promptPick.subscribe((p) => picked.push(p));
    const chip = (fixture.nativeElement as HTMLElement).querySelector<HTMLButtonElement>(
      '.prompt-chip',
    )!;
    chip.click();
    const prompts = (
      TRANSLATIONS['en'] as { chat: { onboarding: { prompts: { onboarding: string } } } }
    ).chat.onboarding.prompts;
    expect(picked).toEqual([prompts.onboarding]);
    expect(chip.textContent?.trim()).toBe(prompts.onboarding);
  });
});
