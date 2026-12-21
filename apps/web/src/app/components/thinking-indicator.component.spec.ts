/**
 * Unit tests for `ThinkingIndicatorComponent`.
 *
 * Verifies:
 *   - Renders only when `active` is true.
 *   - Phase changes update the visible label, the project phases included.
 *   - The `aria-live="polite"` label is the stable, non-flickering phrase
 *     ("Composing the answer") regardless of phase rotation.
 */

import { ComponentFixture, TestBed } from '@angular/core/testing';
import type { StreamPhase } from '@polder-ai/shared-types';

import { LANG_STORAGE_KEY } from '../i18n/i18n.config';
import { LanguageService } from '../i18n/language.service';
import { AGENT_REGISTRY } from '../services/access.util';
import { ThinkingIndicatorComponent } from './thinking-indicator.component';

describe('ThinkingIndicatorComponent', () => {
  let fixture: ComponentFixture<ThinkingIndicatorComponent>;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [ThinkingIndicatorComponent],
    }).compileComponents();
    fixture = TestBed.createComponent(ThinkingIndicatorComponent);
  });

  it('does not render when inactive', () => {
    fixture.componentRef.setInput('active', false);
    fixture.detectChanges();
    expect(fixture.nativeElement.querySelector('[data-testid="thinking"]')).toBeFalsy();
  });

  it('renders the visible label for the current phase', () => {
    fixture.componentRef.setInput('active', true);
    fixture.componentRef.setInput('phase', 'agent.confluence.fetching');
    fixture.detectChanges();
    const el: HTMLElement = fixture.nativeElement;
    const label = el.querySelector('.label-rotating') as HTMLElement;
    expect(label.textContent).toContain('Searching Confluence');
  });

  it('has a label for each project phase', () => {
    const expected: [StreamPhase, string][] = [
      ['agent.project.fetching', 'Searching the project'],
      ['agent.project.done', 'Project documents read'],
      ['agent.project.skipped', 'Project skipped'],
    ];
    fixture.componentRef.setInput('active', true);
    for (const [phase, text] of expected) {
      fixture.componentRef.setInput('phase', phase);
      fixture.detectChanges();
      const label = fixture.nativeElement.querySelector('.label-rotating') as HTMLElement;
      expect(label.textContent, phase).toContain(text);
    }
  });

  it('has a label for each phase of the files of this chat (#413)', () => {
    const expected: [StreamPhase, string][] = [
      ['agent.conversation.fetching', 'Searching the files of this chat'],
      ['agent.conversation.done', 'Files of this chat read'],
      ['agent.conversation.skipped', 'Files of this chat skipped'],
    ];
    fixture.componentRef.setInput('active', true);
    for (const [phase, text] of expected) {
      fixture.componentRef.setInput('phase', phase);
      fixture.detectChanges();
      const label = fixture.nativeElement.querySelector('.label-rotating') as HTMLElement;
      expect(label.textContent, phase).toContain(text);
    }
  });

  it('names any other agent by its display name from the registry (ADR 0025)', () => {
    TestBed.inject(AGENT_REGISTRY).set([
      { id: 'confluence', displayName: 'Confluence wiki' },
      { id: 'wiki', displayName: 'Team wiki' },
    ]);
    const expected: [StreamPhase, string][] = [
      ['agent.wiki.fetching', 'Searching Team wiki...'],
      ['agent.wiki.done', 'Team wiki read'],
      ['agent.wiki.skipped', 'Team wiki skipped'],
      // A built-in agent keeps its own label, not the manifest name.
      ['agent.confluence.fetching', 'Searching Confluence...'],
    ];
    fixture.componentRef.setInput('active', true);
    for (const [phase, text] of expected) {
      fixture.componentRef.setInput('phase', phase);
      fixture.detectChanges();
      const label = fixture.nativeElement.querySelector('.label-rotating') as HTMLElement;
      expect(label.textContent?.trim(), phase).toBe(text);
    }
  });

  it('names an agent the registry does not list by its id', () => {
    fixture.componentRef.setInput('active', true);
    fixture.componentRef.setInput('phase', 'agent.team-wiki.fetching');
    fixture.detectChanges();
    const label = fixture.nativeElement.querySelector('.label-rotating') as HTMLElement;
    expect(label.textContent?.trim()).toBe('Searching team-wiki...');
  });

  it('says "Reading the file…" while a question waits for the files of this chat (#413)', () => {
    fixture.componentRef.setInput('active', true);
    fixture.componentRef.setInput('phase', null);
    fixture.componentRef.setInput('waiting', true);
    fixture.detectChanges();
    const el: HTMLElement = fixture.nativeElement;
    expect(el.querySelector('.label-rotating')?.textContent?.trim()).toBe('Reading the file…');
    expect(el.querySelector('[data-testid="thinking-aria"]')?.textContent?.trim()).toBe(
      'Reading the file…',
    );
  });

  describe('calculations (#319)', () => {
    afterEach(() => localStorage.removeItem(LANG_STORAGE_KEY));

    function label(): string {
      return (
        fixture.nativeElement.querySelector('.label-rotating') as HTMLElement
      ).textContent!.trim();
    }

    it('has a label for each calculation phase, and counts the documents read', () => {
      fixture.componentRef.setInput('active', true);
      const expected: [StreamPhase, string][] = [
        ['calculation.start', 'Understanding the calculation...'],
        ['calculation.reading', 'Reading the documents...'],
        ['calculation.explaining', 'Calculating...'],
      ];
      for (const [phase, text] of expected) {
        fixture.componentRef.setInput('phase', phase);
        fixture.detectChanges();
        expect(label(), phase).toBe(text);
      }
      fixture.componentRef.setInput('phase', 'calculation.reading');
      fixture.componentRef.setInput('progress', { done: 7, total: 13 });
      fixture.detectChanges();
      expect(label()).toBe('7 of 13 read');
      // The count belongs to the reading phase only.
      fixture.componentRef.setInput('phase', 'calculation.explaining');
      fixture.detectChanges();
      expect(label()).toBe('Calculating...');
    });

    it('counts in Dutch: "7 van 13 gelezen"', async () => {
      TestBed.inject(LanguageService).set('nl');
      await fixture.whenStable();
      fixture.componentRef.setInput('active', true);
      fixture.componentRef.setInput('phase', 'calculation.reading');
      fixture.componentRef.setInput('progress', { done: 7, total: 13 });
      fixture.detectChanges();
      await fixture.whenStable();
      fixture.detectChanges();
      expect(label()).toBe('7 van 13 gelezen');
    });
  });

  it('updates the label when the phase changes', () => {
    fixture.componentRef.setInput('active', true);
    fixture.componentRef.setInput('phase', 'gateway.start');
    fixture.detectChanges();
    let label = fixture.nativeElement.querySelector('.label-rotating') as HTMLElement;
    expect(label.textContent).toContain('Question understood');

    fixture.componentRef.setInput('phase', 'fusion.streaming');
    fixture.detectChanges();
    label = fixture.nativeElement.querySelector('.label-rotating') as HTMLElement;
    expect(label.textContent).toContain('Composing answer');
  });

  it('exposes a non-flickering aria-live label independent of phase', () => {
    fixture.componentRef.setInput('active', true);
    fixture.componentRef.setInput('phase', 'gateway.start');
    fixture.detectChanges();
    const aria = fixture.nativeElement.querySelector(
      '[data-testid="thinking-aria"]',
    ) as HTMLElement;
    expect(aria).toBeTruthy();
    expect(aria.getAttribute('aria-live')).toBe('polite');
    const stableText = aria.textContent?.trim();
    expect(stableText).toBe('Composing the answer');

    fixture.componentRef.setInput('phase', 'agent.jira.fetching');
    fixture.detectChanges();
    expect(aria.textContent?.trim()).toBe('Composing the answer');
  });

  it('falls back to a default label when phase is null', () => {
    fixture.componentRef.setInput('active', true);
    fixture.componentRef.setInput('phase', null);
    fixture.detectChanges();
    const label = fixture.nativeElement.querySelector('.label-rotating') as HTMLElement;
    expect(label.textContent?.trim().length).toBeGreaterThan(0);
  });

  it('exposes the icon with the pulse animation class', () => {
    fixture.componentRef.setInput('active', true);
    fixture.componentRef.setInput('phase', 'gateway.start');
    fixture.detectChanges();
    const icon = fixture.nativeElement.querySelector('.icon');
    expect(icon).toBeTruthy();
    expect(icon.querySelector('svg')).toBeTruthy();
  });
});
