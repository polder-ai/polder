/**
 * Inline error block per state: each `kind` renders its own testid and the
 * English texts of the `errors.*` keys; the agent label resolves to the
 * source's display name, and texts that name the portal use the product name.
 */

import { TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import type { SetupStatus } from '@polder-ai/shared-types';

import { LANG_STORAGE_KEY } from '../i18n/i18n.config';
import { i18nText } from '../i18n/i18n-text';
import { LanguageService } from '../i18n/language.service';
import { AGENT_REGISTRY } from '../services/access.util';
import { BrandingService } from '../services/branding.service';
import type { ChatErrorState } from '../services/chat.service';
import { ErrorInlineComponent } from './error-inline.component';

/** A running Polder whose recorded profile misses its answer model (#422). */
function modelsMissing(missing?: string[]): SetupStatus {
  return {
    channel: { available: true, mode: 'running' },
    state: 'models-missing',
    profile: { recorded: true, id: 'apple-silicon-32gb' },
    models: missing ? { verified: false, missing } : { verified: false },
    configs: { present: true },
    folder: { state: 'set', path: '/srv/docs' },
    reload: null,
    services: [],
  };
}

describe('ErrorInlineComponent', () => {
  let originalFetch: typeof fetch;
  /** The paths the component asked the gateway for. */
  let asked: string[];
  /** What GET /api/setup/status answers: 404 (sign-in mode) unless a spec sets it. */
  let setupStatus: { status: number; body: unknown };

  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [ErrorInlineComponent],
      providers: [provideRouter([])],
    });
    originalFetch = globalThis.fetch;
    asked = [];
    setupStatus = { status: 404, body: { statusCode: 404 } };
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      asked.push(new URL(String(input), 'http://127.0.0.1').pathname);
      return new Response(JSON.stringify(setupStatus.body), {
        status: setupStatus.status,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  async function settle(fix: { detectChanges(): void; whenStable(): Promise<unknown> }) {
    for (let i = 0; i < 5; i++) {
      await new Promise((resolve) => setTimeout(resolve, 0));
      fix.detectChanges();
    }
    await fix.whenStable();
  }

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

  it('names a skipped agent beyond the built-in ones by its registry display name', () => {
    TestBed.inject(AGENT_REGISTRY).set([{ id: 'wiki', displayName: 'Team wiki' }]);
    const fix = renderWith({
      kind: 'agent-skipped',
      text: i18nText('errors.chat.agentSkipped'),
      detail: 'wiki down',
      source: 'wiki',
    });
    const el = fix.nativeElement.querySelector('[data-testid="error-inline-agent-skipped"]');
    expect(text(el)).toBe('Source Team wiki was skipped.');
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

  it.each([
    ['en', 'Source Incognito files was skipped.'],
    ['nl', 'Bron Incognitobestanden overgeslagen.'],
  ] as const)('names a skipped incognito search in %s (#385)', async (lang, expected) => {
    TestBed.inject(LanguageService).set(lang);
    const fix = renderWith({
      kind: 'agent-skipped',
      text: i18nText('errors.chat.agentSkipped'),
      detail: 'incognito search failed',
      source: 'incognito',
    });
    await settle(fix);
    const el = fix.nativeElement.querySelector('[data-testid="error-inline-agent-skipped"]');
    expect(text(el)).toBe(expected);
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
      'the inference service, which runs the answer model, and the fusion service',
    );
    expect(el.querySelector('a')).toBeNull();
  });

  it.each([
    ['sign-in mode (404)', { status: 404, body: { statusCode: 404 } }],
    ['not the administrator (403)', { status: 403, body: { code: 'admin_required' } }],
    ['models in place', { status: 200, body: { ...modelsMissing(), state: 'ready' } }],
    [
      'setup mode',
      { status: 200, body: { ...modelsMissing(), channel: { available: true, mode: 'setup' } } },
    ],
  ])(
    'keeps the general fusion hint when the setup status says nothing missing: %s',
    async (_l, reply) => {
      setupStatus = reply;
      const fix = renderWith({
        kind: 'fusion-unavailable',
        text: i18nText('errors.stream.fusion_unavailable'),
        detail: '',
      });
      await settle(fix);
      expect(asked).toContain('/api/setup/status');
      const hint = fix.nativeElement.querySelector('[data-testid="error-inline-fusion-hint"]');
      expect(text(hint)).toContain('inference service');
      expect(fix.nativeElement.querySelector('a')).toBeNull();
    },
  );

  it('names the missing answer model and links to the setup page (#422)', async () => {
    setupStatus = { status: 200, body: modelsMissing(['Qwen3.5-9B-Q4_K_M.gguf']) };
    const fix = renderWith({
      kind: 'fusion-unavailable',
      text: i18nText('errors.stream.fusion_unavailable'),
      detail: '',
    });
    await settle(fix);
    const hint = fix.nativeElement.querySelector('[data-testid="error-inline-fusion-hint"]');
    expect(text(hint)).toContain(
      'The answer model is not installed on this computer: Qwen3.5-9B-Q4_K_M.gguf.',
    );
    expect(text(hint)).not.toContain('fusion service');
    const link: HTMLAnchorElement = hint.querySelector('[data-testid="error-inline-fusion-setup"]');
    expect(link.getAttribute('href')).toBe('/setup');
    expect(text(link)).toBe('Install it on the setup page.');
  });

  it('links to the setup page also when run-all names no model', async () => {
    setupStatus = { status: 200, body: modelsMissing() };
    const fix = renderWith({
      kind: 'fusion-unavailable',
      text: i18nText('errors.stream.fusion_unavailable'),
      detail: '',
    });
    await settle(fix);
    const hint = fix.nativeElement.querySelector('[data-testid="error-inline-fusion-hint"]');
    expect(text(hint)).toContain('The answer model is not installed on this computer.');
    expect(hint.querySelector('[data-testid="error-inline-fusion-setup"]')).not.toBeNull();
  });

  it('asks the setup status only for an answer model failure', async () => {
    const fix = renderWith({ kind: 'fatal', text: i18nText('errors.unknown'), detail: 'boom' });
    await settle(fix);
    expect(asked).toEqual([]);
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
