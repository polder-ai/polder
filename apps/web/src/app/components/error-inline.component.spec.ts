/**
 * Inline error block per state: each `kind` renders its own testid and the
 * English texts of the `errors.*` keys; the agent label resolves to the
 * source's display name, and texts that name the portal use the product name.
 */

import { TestBed } from '@angular/core/testing';

import { i18nText } from '../i18n/i18n-text';
import { BrandingService } from '../services/branding.service';
import type { ChatErrorState } from '../services/chat.service';
import { ErrorInlineComponent } from './error-inline.component';

describe('ErrorInlineComponent', () => {
  beforeEach(() => {
    TestBed.configureTestingModule({ imports: [ErrorInlineComponent] });
  });

  function renderWith(state: ChatErrorState) {
    const fix = TestBed.createComponent(ErrorInlineComponent);
    fix.componentRef.setInput('state', state);
    fix.detectChanges();
    return fix;
  }

  function text(el: Element | null | undefined): string {
    return (el?.textContent ?? '').replace(/\s+/g, ' ').trim();
  }

  it('renders the muted "source skipped" line with the display name for agent-skipped', () => {
    const fix = renderWith({
      kind: 'agent-skipped',
      text: i18nText('errors.chat.agentSkipped'),
      detail: 'filesystem down',
      source: 'filesystem',
    });
    const el = fix.nativeElement.querySelector('[data-testid="error-inline-agent-skipped"]');
    expect(text(el)).toBe('Source Files was skipped.');
  });

  it('names a skipped project by its display name', () => {
    const fix = renderWith({
      kind: 'agent-skipped',
      text: i18nText('errors.chat.agentSkipped'),
      detail: 'project search failed',
      source: 'project',
    });
    const el = fix.nativeElement.querySelector('[data-testid="error-inline-agent-skipped"]');
    expect(text(el)).toBe('Source Project was skipped.');
  });

  it('keeps an unknown source as it is', () => {
    const fix = renderWith({
      kind: 'agent-skipped',
      text: i18nText('errors.chat.agentSkipped'),
      detail: '',
      source: 'wiki',
    });
    const el = fix.nativeElement.querySelector('[data-testid="error-inline-agent-skipped"]');
    expect(text(el)).toBe('Source wiki was skipped.');
  });

  it('renders the all-failed block with a retry button', () => {
    const fix = renderWith({
      kind: 'all-agents-failed',
      text: i18nText('errors.chat.allFailed.title'),
      detail: '',
    });
    const el: HTMLElement = fix.nativeElement.querySelector(
      '[data-testid="error-inline-all-failed"]',
    );
    expect(text(el.querySelector('.title'))).toBe('No answer available');
    expect(text(el.querySelector('.action'))).toBe('Try again');
  });

  it('renders the fusion block with a hint for administrators, not a link', () => {
    const fix = renderWith({
      kind: 'fusion-unavailable',
      text: i18nText('errors.stream.fusion_unavailable'),
      detail: 'fusion died',
    });
    const el: HTMLElement = fix.nativeElement.querySelector('[data-testid="error-inline-fusion"]');
    expect(text(el.querySelector('.title'))).toBe('The local answer model is not available.');
    expect(text(el.querySelector('[data-testid="error-inline-fusion-hint"]'))).toContain(
      'fusion service',
    );
    expect(el.querySelector('a')).toBeNull();
  });

  it('renders the fatal block with the state text, never the technical detail', () => {
    const fix = renderWith({
      kind: 'fatal',
      text: i18nText('errors.rate_limited'),
      detail: 'boom',
    });
    const el: HTMLElement = fix.nativeElement.querySelector('[data-testid="error-inline-fatal"]');
    expect(text(el.querySelector('.title'))).toBe(
      'Too many requests in a short time. Wait a moment and try again.',
    );
    expect(el.textContent).not.toContain('boom');
  });

  function rename(productName: string): void {
    TestBed.inject(BrandingService).apply({
      productName,
      colors: {
        light: { accent: '#2a7354', secondary: '#7a5810' },
        dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
      },
    });
  }

  it('names the configured product in the fusion hint', () => {
    rename("Acme O'Neil");
    const fix = renderWith({
      kind: 'fusion-unavailable',
      text: i18nText('errors.stream.fusion_unavailable'),
      detail: '',
    });
    const hint = fix.nativeElement.querySelector('[data-testid="error-inline-fusion-hint"]');
    expect(text(hint)).toContain("If Acme O'Neil just started");
  });

  it('names the configured product in a fatal text, and follows a rename', () => {
    rename('Acme Docs');
    const fix = renderWith({
      kind: 'fatal',
      text: i18nText('errors.api.fusion_unavailable'),
      detail: '',
    });
    const title = fix.nativeElement.querySelector('[data-testid="error-inline-fatal"] .title');
    expect(text(title)).toMatch(/^Acme Docs is still starting/);
    rename('Example Works');
    fix.detectChanges();
    expect(text(title)).toMatch(/^Example Works is still starting/);
  });

  it('emits retry when the retry button is clicked', () => {
    const fix = renderWith({ kind: 'fatal', text: i18nText('errors.unknown'), detail: 'boom' });
    let count = 0;
    fix.componentInstance.retry.subscribe(() => count++);
    (fix.nativeElement.querySelector('.action') as HTMLButtonElement).click();
    expect(count).toBe(1);
  });
});
