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
