/**
 * Behaviour spec for `LogoUploadComponent`: a chosen file is processed (a stand-in for the
 * canvas work) and previewed with its palette proposal; "Use this logo" POSTs one multipart
 * field per variant and emits the answer; the reset DELETEs; a refused file and the gateway's
 * `invalid_logo`, `locked` and network errors show their texts. `fetch` is replaced for each
 * test; nothing leaves the test. Runs zoneless.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { LOGO_VARIANTS, type AppSettingsResponse } from '@polder-ai/shared-types';

import { DEFAULT_PALETTE, type PaletteColors } from '../../services/palette.util';
import { LOGO_API_URL, LOGO_PROCESSOR, LogoUploadComponent } from './logo-upload.component';
import { LogoFileProblem, type ProcessedLogo } from './logo.util';

const LOGO_ID = '0123456789abcdef0123456789abcdef';
const PNG_DATA_URL = 'data:image/png;base64,iVBORw0KGgo=';
const PROPOSAL: PaletteColors = {
  light: { accent: '#1d4ed8', secondary: '#7c2d12' },
  dark: { accent: '#93c5fd', secondary: '#fdba74' },
};

function processed(): ProcessedLogo {
  return {
    files: new Map(LOGO_VARIANTS.map((v) => [v, new Blob([v], { type: 'image/png' })])),
    proposal: structuredClone(PROPOSAL),
    previews: { logo: PNG_DATA_URL, favicon: PNG_DATA_URL, maskable: PNG_DATA_URL },
  };
}

function settingsResponse(logoId?: string): AppSettingsResponse {
  return {
    settings: {
      branding: {
        productName: 'Polder AI',
        colors: structuredClone(DEFAULT_PALETTE),
        mascot: true,
      },
      assistant: { name: 'Berta', gender: 'female' },
      language: 'en',
      projects: { maxFileSizeMb: 25 },
      feedback: { enabled: false },
    },
    overridden: [],
    locked: false,
    ...(logoId ? { logoId } : {}),
  };
}

async function settle(fixture: ComponentFixture<unknown>): Promise<void> {
  for (let i = 0; i < 4; i++) {
    await new Promise<void>((resolve) => setTimeout(resolve));
    fixture.detectChanges();
  }
}

function q<T extends HTMLElement>(root: HTMLElement, testId: string): T {
  return root.querySelector<T>(`[data-testid="${testId}"]`) as T;
}

describe('LogoUploadComponent', () => {
  let originalFetch: typeof fetch;
  let calls: { url: string; init: RequestInit }[];

  function answer(status: number, body: unknown): void {
    globalThis.fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
      calls.push({ url: String(input), init });
      return new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
  }

  beforeEach(() => {
    calls = [];
    originalFetch = globalThis.fetch;
  });
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  async function setup(
    process: (file: Blob) => Promise<ProcessedLogo> = async () => processed(),
    logoId: string | null = null,
  ) {
    TestBed.configureTestingModule({
      imports: [LogoUploadComponent],
      providers: [provideZonelessChangeDetection(), { provide: LOGO_PROCESSOR, useValue: process }],
    });
    const fixture = TestBed.createComponent(LogoUploadComponent);
    fixture.componentRef.setInput('logoId', logoId);
    const changed: AppSettingsResponse[] = [];
    const proposed: PaletteColors[] = [];
    fixture.componentInstance.changed.subscribe((r) => changed.push(r));
    fixture.componentInstance.paletteProposed.subscribe((p) => proposed.push(p));
    fixture.detectChanges();
    await settle(fixture);
    return { fixture, el: fixture.nativeElement as HTMLElement, changed, proposed };
  }

  async function choose(fixture: ComponentFixture<unknown>, el: HTMLElement): Promise<void> {
    const input = q<HTMLInputElement>(el, 'logo-file');
    const file = new File([new Uint8Array([0x89, 0x50])], 'logo.png', { type: 'image/png' });
    Object.defineProperty(input, 'files', { value: [file], configurable: true });
    input.dispatchEvent(new Event('change'));
    await settle(fixture);
  }

  it('previews a chosen logo with its icons and the palette proposal', async () => {
    const { fixture, el } = await setup();
    expect(q(el, 'logo-current').textContent).toContain('default Polder logo');
    expect(q(el, 'logo-previews')).toBeNull();
    await choose(fixture, el);
    const images = q(el, 'logo-previews').querySelectorAll('img');
    expect(images).toHaveLength(3);
    for (const img of Array.from(images)) expect(img.getAttribute('src')).toBe(PNG_DATA_URL);
    expect(q(el, 'logo-proposal-light').textContent).toContain(
      'Light theme: accent #1d4ed8, secondary #7c2d12',
    );
    expect(q(el, 'logo-proposal-dark').textContent).toContain('#93c5fd');
  });

  it('emits the proposal when the admin takes it, and saves nothing', async () => {
    const { fixture, el, proposed } = await setup();
    await choose(fixture, el);
    answer(500, {});
    q<HTMLButtonElement>(el, 'logo-use-proposal').click();
    expect(proposed).toEqual([PROPOSAL]);
    expect(calls).toEqual([]);
  });

  it('uploads one multipart field per variant with the cookies, then emits the answer', async () => {
    const { fixture, el, changed } = await setup();
    await choose(fixture, el);
    answer(201, settingsResponse(LOGO_ID));
    q<HTMLButtonElement>(el, 'logo-upload').click();
    await settle(fixture);

    expect(calls).toHaveLength(1);
    expect(calls[0]!.url).toBe(LOGO_API_URL);
    expect(calls[0]!.init.method).toBe('POST');
    expect(calls[0]!.init.credentials).toBe('include');
    // The browser writes the multipart Content-Type with its boundary.
    expect(new Headers(calls[0]!.init.headers).has('Content-Type')).toBe(false);
    const form = calls[0]!.init.body as FormData;
    expect([...form.keys()].sort()).toEqual([...LOGO_VARIANTS].sort());
    expect((form.get('favicon-16') as File).name).toBe('favicon-16.png');
    expect(changed.map((r) => r.logoId)).toEqual([LOGO_ID]);
    expect(el.textContent).toContain('Logo saved.');
    expect(q(el, 'logo-previews')).toBeNull();
  });

  it('shows the gateway’s reason per variant for a 400 invalid_logo', async () => {
    const { fixture, el, changed } = await setup();
    await choose(fixture, el);
    answer(400, {
      statusCode: 400,
      error: 'Bad Request',
      code: 'invalid_logo',
      message: 'Invalid logo files: icon-512',
      fieldErrors: { 'icon-512': 'must be 512x512 pixels, got 511x511' },
    });
    q<HTMLButtonElement>(el, 'logo-upload').click();
    await settle(fixture);
    const error = q(el, 'logo-error').textContent ?? '';
    expect(error).toContain('The server refused the logo files');
    expect(error).toContain('icon-512');
    expect(error).toContain('must be 512x512 pixels, got 511x511');
    expect(changed).toEqual([]);
    // The set stays, to try again.
    expect(q(el, 'logo-upload')).not.toBeNull();
  });

  it.each([
    [409, { code: 'locked' }, 'locked in the server configuration'],
    [403, { code: 'untrusted_request' }, ''],
  ])('shows the usual text for a %i', async (status, body, text) => {
    const { fixture, el } = await setup();
    await choose(fixture, el);
    answer(status, { statusCode: status, ...body });
    q<HTMLButtonElement>(el, 'logo-upload').click();
    await settle(fixture);
    expect(q(el, 'logo-error').textContent?.trim()).not.toBe('');
    if (text) expect(q(el, 'logo-error').textContent).toContain(text);
  });

  it('says so when the network fails', async () => {
    const { fixture, el } = await setup();
    await choose(fixture, el);
    globalThis.fetch = (async () => {
      throw new TypeError('Failed to fetch');
    }) as typeof fetch;
    q<HTMLButtonElement>(el, 'logo-upload').click();
    await settle(fixture);
    expect(q(el, 'logo-error')).not.toBeNull();
  });

  it.each([
    ['notPng', 'not a PNG file'],
    ['tooLarge', 'larger than 10 MB'],
    ['tooManyPixels', 'larger than 8192 pixels'],
    ['unreadable', 'cannot read this image'],
  ] as const)('explains a refused file (%s) and sends nothing', async (code, text) => {
    answer(500, {});
    const { fixture, el } = await setup(async () => {
      throw new LogoFileProblem(code);
    });
    await choose(fixture, el);
    expect(q(el, 'logo-error').textContent).toContain(text);
    expect(q(el, 'logo-upload')).toBeNull();
    expect(calls).toEqual([]);
  });

  it('offers the reset only with an uploaded logo; it DELETEs and emits the answer', async () => {
    const { fixture, el, changed } = await setup(undefined, LOGO_ID);
    expect(q(el, 'logo-current').textContent).toContain('uploaded logo is in use');
    answer(200, settingsResponse());
    q<HTMLButtonElement>(el, 'logo-reset').click();
    await settle(fixture);
    expect(calls.map((c) => [c.url, c.init.method])).toEqual([[LOGO_API_URL, 'DELETE']]);
    expect(changed).toHaveLength(1);
    expect(changed[0]!.logoId).toBeUndefined();
    expect(el.textContent).toContain('The default logo is back.');
  });

  it('offers no reset while the default logo applies', async () => {
    const { el } = await setup();
    expect(q(el, 'logo-reset')).toBeNull();
  });

  it('is read-only when disabled', async () => {
    const { fixture, el } = await setup(undefined, LOGO_ID);
    fixture.componentRef.setInput('disabled', true);
    fixture.detectChanges();
    expect(q<HTMLInputElement>(el, 'logo-file').disabled).toBe(true);
    expect(q(el, 'logo-reset')).toBeNull();
  });
});
