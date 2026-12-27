/**
 * Behaviour spec for the setup wizard page (SetupPageComponent) against a fake gateway:
 * `fetch` is replaced by a table of answers per route, polling runs with short intervals, and
 * nothing leaves the test. Covers the states before the flow (no channel, sign-in mode), the
 * hardware choice, a download only after the network confirmation, job progress and its end,
 * a refusal after setup, the finish and indexing, resuming a job after a reload, plain-text
 * rendering of every server text, focus on step changes, and that polling stops with the page.
 */

import { provideHttpClient } from '@angular/common/http';
import { provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { TranslocoService } from '@jsverse/transloco';
import type {
  AppLanguage,
  AppSettingKey,
  AppSettingsResponse,
  FoundPack,
  SetupHardwareResult,
  SetupJob,
  SetupJobProgress,
  SetupStatus,
} from '@polder-ai/shared-types';

import { BrandingService, BRANDING_CACHE_KEY } from '../../services/branding.service';
import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { LanguageService } from '../../i18n/language.service';
import { SetupPageComponent } from './setup.component';
import { SETUP_JOB_STORAGE_KEY, SETUP_POLL_INTERVALS } from './setup.state';

const STATUS_MS = 40;
const JOB_MS = 20;

interface Call {
  method: string;
  path: string;
  body: unknown;
}

interface Reply {
  status: number;
  body: unknown;
}

type Route = (call: Call) => Reply;

const HTML = '<img src="x" onerror="alert(1)"><b>bold</b><script>alert(2)</script>';

const HARDWARE: SetupHardwareResult = {
  profile_id: 'cpu-16gb',
  reason: 'This computer has 16 GB of memory and no graphics card that llama.cpp can use.',
  candidates: [
    { profile_id: 'cpu-16gb', score: 2, matched: ['memory'] },
    { profile_id: 'cpu-8gb', score: 1, matched: ['memory'] },
  ],
  warnings: [],
  needs_confirmation: false,
  current_profile_id: null,
  fingerprint: 'fp',
  hardware_changes: [],
  ties: [],
  fallback: false,
  hardware_changed: false,
  notices: [],
  profile_to_use: 'cpu-16gb',
  state_file: '/data/state.json',
  hardware: {
    os: 'linux',
    platform: 'Linux',
    os_version: '6.8',
    arch: 'x86_64',
    python_arch: 'x86_64',
    translated: false,
    cpu: {
      name: 'Example CPU',
      logical_cores: 8,
      physical_cores: 4,
      avx2: true,
      avx512f: false,
      neon: null,
    },
    memory: { visible_bytes: 16 * 1024 ** 3, installed_bytes: 16 * 1024 ** 3 },
    gpus: [],
    llama: null,
    errors: [],
    schema_version: 1,
  },
};

/** A pack for the profile the admin confirms (cpu-16gb), and one for another profile. */
const PACK_MATCH: FoundPack = {
  path: '/Users/example/Desktop/polder-models-cpu-16gb.zip',
  size: 4_200_000_000,
  modified: '2026-11-20T09:30:00+01:00',
  profile: 'cpu-16gb',
};
const PACK_OTHER: FoundPack = {
  path: '/Users/example/Downloads/polder-models-cpu-8gb.zip',
  size: 2_500_000_000,
  modified: '2026-11-21T10:00:00+01:00',
  profile: 'cpu-8gb',
};

const READY_SERVICES: SetupStatus['services'] = [
  { name: 'api', state: 'running', health: 'ok' },
  { name: 'filesystem-agent', state: 'running', health: 'ok' },
  { name: 'inference', state: 'running', health: 'ok' },
  { name: 'embedding-shared', state: 'running', health: 'ok' },
];

function status(over: Partial<SetupStatus> = {}): SetupStatus {
  return {
    channel: { available: true, mode: 'setup' },
    state: 'models-missing',
    profile: { recorded: false, id: null },
    models: { verified: false },
    configs: { present: false },
    folder: { state: 'sample', path: '/srv/polder/sample' },
    reload: { state: 'idle', profile: null, error: null, startedAt: null, endedAt: null },
    services: [{ name: 'api', state: 'running', health: 'ok' }],
    ...over,
  };
}

function ready(over: Partial<SetupStatus> = {}): SetupStatus {
  return status({
    state: 'ready',
    profile: { recorded: true, id: 'cpu-16gb' },
    models: { verified: true },
    configs: { present: true },
    ...over,
  });
}

function running(over: Partial<SetupStatus> = {}): SetupStatus {
  return ready({ channel: { available: true, mode: 'running' }, ...over });
}

function job(over: Partial<SetupJob> = {}): SetupJob {
  return {
    id: 'job-1',
    kind: 'hardware',
    state: 'running',
    progress: null,
    result: null,
    error: null,
    startedAt: null,
    endedAt: null,
    ...over,
  };
}

function progress(over: Partial<SetupJobProgress> = {}): SetupJobProgress {
  return {
    step: 'download the models',
    step_index: 1,
    steps: 3,
    model: 'qwen',
    file: 'qwen-q4.gguf',
    phase: 'download',
    bytes: 1_500_000_000,
    total: 3_000_000_000,
    rate: 25_000_000,
    eta: 60,
    ...over,
  };
}

const ok = (body: unknown, code = 200): Reply => ({ status: code, body });

/** GET /api/settings as the gateway answers it, with the language that applies. */
function appSettings(
  language: AppLanguage,
  overridden: AppSettingKey[] = [],
  locked = false,
): AppSettingsResponse {
  return {
    settings: {
      branding: {
        productName: 'Polder AI',
        colors: {
          light: { accent: '#1d4ed8', secondary: '#0f766e' },
          dark: { accent: '#93c5fd', secondary: '#5eead4' },
        },
        mascot: true,
      },
      assistant: { name: 'Berta', gender: 'female' },
      language,
      projects: { maxFileSizeMb: 25 },
      feedback: { enabled: false },
    },
    overridden,
    locked,
  };
}

/** The fake gateway: one answer per `METHOD /path`, every call recorded. */
class Gateway {
  readonly calls: Call[] = [];
  readonly routes = new Map<string, Route>();

  on(key: string, route: Route | Reply): this {
    this.routes.set(key, typeof route === 'function' ? route : () => route);
    return this;
  }

  status(body: SetupStatus | (() => SetupStatus)): this {
    return this.on('GET /api/setup/status', () => ok(typeof body === 'function' ? body() : body));
  }

  count(key: string): number {
    return this.calls.filter((c) => `${c.method} ${c.path}` === key).length;
  }

  install(): void {
    globalThis.fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const method = init.method ?? 'GET';
      const path = new URL(String(input)).pathname;
      const call: Call = {
        method,
        path,
        body: typeof init.body === 'string' ? JSON.parse(init.body) : undefined,
      };
      this.calls.push(call);
      const route = this.routes.get(`${method} ${path}`);
      const reply = route ? route(call) : { status: 404, body: { statusCode: 404 } };
      return new Response(JSON.stringify(reply.body), {
        status: reply.status,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
  }
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

describe('SetupPageComponent', () => {
  let originalFetch: typeof fetch;
  let gateway: Gateway;
  let fixture: ComponentFixture<SetupPageComponent> | null;
  /** How long a search for model packs may run; the page's default unless a spec sets it. */
  let packSearchMax: number | undefined;

  beforeEach(() => {
    originalFetch = globalThis.fetch;
    gateway = new Gateway();
    gateway.install();
    fixture = null;
    packSearchMax = undefined;
    localStorage.removeItem(SETUP_JOB_STORAGE_KEY);
  });

  afterEach(() => {
    fixture?.destroy();
    fixture?.nativeElement.remove();
    globalThis.fetch = originalFetch;
    localStorage.removeItem(SETUP_JOB_STORAGE_KEY);
    localStorage.removeItem(BRANDING_CACHE_KEY);
    document.documentElement.removeAttribute('style');
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  function render(): ComponentFixture<SetupPageComponent> {
    TestBed.configureTestingModule({
      imports: [SetupPageComponent],
      providers: [
        provideZonelessChangeDetection(),
        provideRouter([]),
        provideHttpClient(),
        provideHttpClientTesting(),
        {
          provide: SETUP_POLL_INTERVALS,
          useValue: { status: STATUS_MS, job: JOB_MS, packSearchMax },
        },
      ],
    });
    fixture = TestBed.createComponent(SetupPageComponent);
    document.body.appendChild(fixture.nativeElement);
    fixture.detectChanges();
    return fixture;
  }

  function el(): HTMLElement {
    return fixture!.nativeElement as HTMLElement;
  }

  function q<T extends HTMLElement = HTMLElement>(testId: string): T | null {
    return el().querySelector<T>(`[data-testid="${testId}"]`);
  }

  function step(): string | null {
    return el().querySelector('section.step')?.getAttribute('data-step') ?? null;
  }

  /** Lets the page poll and render until `check` holds (or fails after a second). */
  async function until(check: () => boolean, what: string): Promise<void> {
    for (let i = 0; i < 200; i++) {
      fixture!.detectChanges();
      if (check()) return;
      await sleep(5);
    }
    throw new Error(`timed out waiting for ${what}; step ${step()}`);
  }

  async function click(testId: string): Promise<void> {
    await until(() => q(testId) !== null, testId);
    q(testId)!.click();
    fixture!.detectChanges();
    await sleep(0);
    fixture!.detectChanges();
  }

  function type(testId: string, value: string): void {
    const input = q<HTMLInputElement>(testId)!;
    input.value = value;
    input.dispatchEvent(new Event('input'));
    fixture!.detectChanges();
  }

  /** The hardware step, answered with HARDWARE, up to a confirmed profile. */
  async function throughHardware(profile = 'cpu-16gb'): Promise<void> {
    gateway.on('POST /api/setup/hardware', ok(job({ state: 'succeeded', result: HARDWARE }), 202));
    render();
    await until(() => q('recommendation') !== null, 'the recommendation');
    if (profile !== 'cpu-16gb') q<HTMLInputElement>(`profile-${profile}`)!.click();
    await click('confirm-profile');
    await until(() => step() === 'models', 'the models step');
  }

  /* ---- before the flow ------------------------------------------------------------- */

  it('explains that Polder must be started with the launcher without a control channel', async () => {
    gateway.status(status({ channel: { available: false, mode: null }, state: null }));
    render();

    await until(() => step() === 'no-channel', 'the no-channel view');

    expect(el().textContent).toContain('Start Polder AI with the launcher');
    expect(el().querySelector('code')?.textContent).toBe('Polder.cmd');
    expect(gateway.count('POST /api/setup/hardware')).toBe(0);
  });

  it('explains on a 404 that the wizard is for single-user installs, and stops polling', async () => {
    gateway.on('GET /api/setup/status', { status: 404, body: { statusCode: 404, message: 'x' } });
    render();

    await until(() => q('sign-in') !== null, 'the sign-in view');
    const polls = gateway.count('GET /api/setup/status');
    await sleep(STATUS_MS * 4);

    expect(q('sign-in')!.textContent).toContain('single-user installations');
    expect(gateway.count('GET /api/setup/status')).toBe(polls);
  });

  /* ---- the configured product name ------------------------------------------------- */

  const BRAND_COLORS = {
    light: { accent: '#2a7354', secondary: '#7a5810' },
    dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
  };

  /** Saves a product name the way the branding step (or the gateway) does. */
  function rename(productName: string): void {
    TestBed.inject(BrandingService).apply({ productName, colors: BRAND_COLORS });
    fixture!.detectChanges();
  }

  it('names the configured product in the launcher view, and keeps the launcher file names', async () => {
    gateway.status(status({ channel: { available: false, mode: null }, state: null }));
    render();
    await until(() => step() === 'no-channel', 'the no-channel view');
    // Before a name is saved, the default product name shows.
    expect(el().querySelector('h1')!.textContent).toContain('Start Polder AI with the launcher');

    rename('AcmeGPT');
    const text = q('no-channel')!.parentElement!.textContent!;

    expect(el().querySelector('h1')!.textContent).toContain('Start AcmeGPT with the launcher');
    expect(text).toContain('runs when AcmeGPT is started with the launcher');
    expect(text).toContain('when AcmeGPT is ready for setup');
    expect(text).not.toContain('Polder AI');
    // The files and the folder keep their names.
    const codes = [...el().querySelectorAll('code')].map((c) => c.textContent);
    expect(codes).toContain('Polder.cmd');
    expect(codes).toContain('Polder.command');
    expect(text).toContain('in the Polder folder');

    TestBed.inject(TranslocoService).setActiveLang('nl');
    fixture!.detectChanges();
    expect(el().querySelector('h1')!.textContent).toContain('Start AcmeGPT met het startprogramma');
    expect(q('no-channel')!.textContent).toContain('de supervisor van AcmeGPT');
    expect(el().textContent).toContain('in de map van Polder');
    expect([...el().querySelectorAll('code')].map((c) => c.textContent)).toEqual(
      expect.arrayContaining(['Polder.cmd', 'Polder.command']),
    );
  });

  it('names the configured product in the error and status texts', async () => {
    gateway.on('GET /api/setup/status', {
      status: 503,
      body: { statusCode: 503, code: 'unavailable', message: 'down' },
    });
    render();
    rename('AcmeGPT');
    await until(() => step() === 'unreachable', 'the unreachable view');

    expect(el().querySelector('h1')!.textContent).toContain('AcmeGPT does not answer');
    expect(el().textContent).toContain('check that AcmeGPT still runs');
    expect(q('status-error')!.textContent).toContain(
      'The supervisor of AcmeGPT does not answer. Start AcmeGPT with the launcher.',
    );
    expect(el().textContent).not.toContain('Polder AI');

    TestBed.inject(TranslocoService).setActiveLang('nl');
    fixture!.detectChanges();
    expect(el().querySelector('h1')!.textContent).toContain('AcmeGPT antwoordt niet');
    expect(q('status-error')!.textContent).toContain('De supervisor van AcmeGPT antwoordt niet');
  });

  it('names the configured product in the finished texts, and keeps the command names', async () => {
    gateway.status(running({ problem: 'the log is unreadable' }));
    gateway.on(
      'POST /api/setup/folder',
      ok({ id: 'fs-3', kind: 'filesystem-root', state: 'running' }, 202),
    );
    gateway.on(
      'GET /api/setup/jobs/fs-3',
      ok(
        job({
          id: 'fs-3',
          kind: 'filesystem-root',
          state: 'succeeded',
          result: { config: 'c', root: '/docs' },
        }),
      ),
    );
    render();
    rename('AcmeGPT');
    await until(() => step() === 'finished', 'the finished view');

    expect(el().querySelector('h1')!.textContent).toContain('AcmeGPT is set up');
    expect(q('status-problem')!.textContent).toContain('AcmeGPT could not read part of its setup');
    expect(el().textContent).toContain('AcmeGPT is running.');
    expect(el().textContent).toContain('stop AcmeGPT, delete');
    // "Polder data folder" names a folder on disk.
    expect(el().textContent).toContain('in your Polder data folder');

    type('folder-path', '/Users/Shared/Documents');
    await click('folder-set');
    await until(() => q('restart-note') !== null, 'the restart note');

    const note = q('restart-note')!.textContent!;
    expect(note).toContain('Restart AcmeGPT so it uses the new folder');
    expect(note).toContain('Polder.cmd stop');
    expect(note).toContain('./Polder.command stop');
    expect(note).toContain('polder stop');
    expect(q('restart-first')!.textContent).toContain('Restart AcmeGPT first');

    TestBed.inject(TranslocoService).setActiveLang('nl');
    fixture!.detectChanges();
    expect(el().querySelector('h1')!.textContent).toContain('AcmeGPT is geïnstalleerd');
    expect(q('restart-note')!.textContent).toContain('Start AcmeGPT opnieuw');
    expect(q('restart-note')!.textContent).toContain('Polder.cmd stop');
  });

  /* ---- hardware -------------------------------------------------------------------- */

  it('detects the hardware by itself and lets the admin pick another candidate', async () => {
    gateway.status(status());
    let polls = 0;
    gateway.on('POST /api/setup/hardware', ok(job({ id: 'hw-1' }), 202));
    gateway.on('GET /api/setup/jobs/hw-1', () =>
      ++polls < 2
        ? ok(job({ id: 'hw-1', progress: progress({ step: 'detect', file: null, bytes: null }) }))
        : ok(job({ id: 'hw-1', state: 'succeeded', result: HARDWARE })),
    );
    render();

    await until(() => q('recommendation') !== null, 'the recommendation');

    expect(q('recommended-profile')!.textContent).toBe('cpu-16gb');
    expect(q('recommendation-reason')!.textContent).toContain('16 GB of memory');
    expect(q('hardware-summary')!.textContent).toContain('Example CPU');
    expect(q<HTMLInputElement>('profile-cpu-16gb')!.checked).toBe(true);

    q<HTMLInputElement>('profile-cpu-8gb')!.click();
    await click('confirm-profile');
    await until(() => step() === 'models', 'the models step');

    expect(q('models-profile')!.textContent).toBe('cpu-8gb');
    expect(gateway.count('POST /api/setup/hardware')).toBe(1);
  });

  /** A hardware result from a newer SDK: the sentence and the warnings with their codes (#391). */
  const CODED: SetupHardwareResult = {
    ...HARDWARE,
    profile_id: 'amd-unified-64gb',
    profile_to_use: 'amd-unified-64gb',
    candidates: [{ profile_id: 'amd-unified-64gb', score: 4, matched: ['memory'] }],
    reason: 'Recommended: amd-unified-64gb. This computer has 96 GB of memory and more.',
    reason_code: 'recommended',
    reason_params: {
      profile: 'amd-unified-64gb',
      memory_gb: 96,
      gpu: 'unified',
      gpu_name: 'AMD Radeon(TM) 8060S Graphics',
      gpu_memory_gb: null,
      because: 'it runs the language model on the graphics processor.',
    },
    warnings: ['llama.cpp was not asked which devices it can use', 'something newer'],
    warning_details: [
      {
        code: 'backends_inferred',
        params: {},
        text: 'llama.cpp was not asked which devices it can use',
      },
      { code: 'from_a_newer_sdk', params: {}, text: 'something newer' },
    ],
  };

  it('shows the recommendation and the llama.cpp warning in Dutch on a Dutch page (#391)', async () => {
    localStorage.setItem(LANG_STORAGE_KEY, 'nl');
    gateway.status(status());
    gateway.on('POST /api/setup/hardware', ok(job({ state: 'succeeded', result: CODED }), 202));
    render();
    TestBed.inject(TranslocoService).setActiveLang('nl');
    await until(() => q('recommendation') !== null, 'the recommendation');

    const reason = q('recommendation-reason')!.textContent!.replace(/\s+/g, ' ').trim();
    expect(reason).toBe(
      'Aanbevolen: amd-unified-64gb. Deze computer heeft 96 GB geheugen en een grafische ' +
        'processor die dat geheugen deelt (AMD Radeon(TM) 8060S Graphics), dus draaien het ' +
        'taalmodel en de embeddings op de grafische processor via Vulkan, wat ongeveer twee tot ' +
        'drie keer sneller antwoordt dan de processor alleen.',
    );
    const warnings = [...el().querySelectorAll('[data-testid="hardware-warning"]')].map((w) =>
      w.textContent!.trim(),
    );
    expect(warnings[0]).toContain('llama.cpp is niet gevraagd welke apparaten het kan gebruiken');
    // A code this page does not know shows the English text as it came.
    expect(warnings[1]).toBe('something newer');
  });

  it('shows the hardware notice in Dutch, and an older SDK notice as it came (#261)', async () => {
    localStorage.setItem(LANG_STORAGE_KEY, 'nl');
    gateway.status(status());
    const withNotices: SetupHardwareResult = {
      ...CODED,
      notices: ["This computer's hardware changed since cpu-16gb was chosen; it stays."],
      notice_details: [
        {
          code: 'hardware_changed_kept',
          params: {
            profile: 'amd-unified-64gb',
            changes: [{ field: 'memory_gb', before: 32, after: 96 }],
          },
          text: "This computer's hardware changed since amd-unified-64gb was chosen (memory 32 GB -> 96 GB); amd-unified-64gb still fits and stays.",
        },
        { code: 'from_a_newer_sdk', params: {}, text: 'a newer notice' },
        {
          code: 'hardware_changed_kept',
          params: {},
          text: 'The hardware changed; the profile stays.',
        },
      ],
    };
    gateway.on(
      'POST /api/setup/hardware',
      ok(job({ state: 'succeeded', result: withNotices }), 202),
    );
    render();
    TestBed.inject(TranslocoService).setActiveLang('nl');
    await until(() => q('recommendation') !== null, 'the recommendation');

    const notices = [...el().querySelectorAll('[data-testid="hardware-notice"]')].map((n) =>
      n.textContent!.replace(/\s+/g, ' ').trim(),
    );
    expect(notices[0]).toBe(
      'De hardware van deze computer is veranderd sinds amd-unified-64gb werd gekozen ' +
        '(geheugen 32 GB → 96 GB). amd-unified-64gb past nog steeds en blijft gekozen.',
    );
    expect(notices[1]).toBe('a newer notice');
    // A known code without its profile has no values to fill: the English detail text shows.
    expect(notices[2]).toBe('The hardware changed; the profile stays.');
    expect(notices).toHaveLength(3);
  });

  it('shows no notice when the SDK sends none', async () => {
    gateway.status(status());
    gateway.on('POST /api/setup/hardware', ok(job({ state: 'succeeded', result: CODED }), 202));
    render();
    await until(() => q('recommendation') !== null, 'the recommendation');

    expect(q('hardware-notice')).toBeNull();
  });

  it('keeps the English sentence of an older SDK, and a profile it does not know (#391)', async () => {
    gateway.status(status());
    const other: SetupHardwareResult = {
      ...CODED,
      reason_params: { ...CODED.reason_params!, profile: 'my-own-profile' },
    };
    gateway.on('POST /api/setup/hardware', ok(job({ state: 'succeeded', result: other }), 202));
    render();
    await until(() => q('recommendation') !== null, 'the recommendation');
    // English page: the profile's own English words end the sentence.
    expect(q('recommendation-reason')!.textContent).toContain(
      'so it runs the language model on the graphics processor.',
    );
    TestBed.inject(TranslocoService).setActiveLang('nl');
    fixture!.detectChanges();
    expect(q('recommendation-reason')!.textContent).toContain(
      'dus past dit profiel er het best bij.',
    );
  });

  it('offers a smaller profile that can run here, marked, and keeps the recommendation selected', async () => {
    gateway.status(status());
    gateway.on(
      'POST /api/setup/hardware',
      ok(
        job({
          state: 'succeeded',
          result: {
            ...HARDWARE,
            candidates: [
              ...HARDWARE.candidates,
              { profile_id: 'cpu-4gb', score: 1, matched: ['os'], recommended: false },
            ],
          },
        }),
        202,
      ),
    );
    render();
    await until(() => q('recommendation') !== null, 'the recommendation');

    expect(q<HTMLInputElement>('profile-cpu-16gb')!.checked).toBe(true);
    const tags = el().querySelectorAll('[data-testid="not-recommended-tag"]');
    expect(tags).toHaveLength(1);
    expect(tags[0]!.closest('label')!.textContent).toContain('cpu-4gb');
    expect(tags[0]!.textContent).toContain('not recommended for this computer');

    q<HTMLInputElement>('profile-cpu-4gb')!.click();
    await click('confirm-profile');
    await until(() => step() === 'models', 'the models step');

    expect(q('models-profile')!.textContent).toBe('cpu-4gb');
  });

  it('shows the download and disk space of every choice and names them before the download', async () => {
    gateway.status(status());
    gateway.on(
      'POST /api/setup/hardware',
      ok(
        job({
          state: 'succeeded',
          result: {
            ...HARDWARE,
            downloads: {
              'cpu-16gb': { download_bytes: 3_900_000_000, disk_bytes: 4_875_000_000 },
              'cpu-8gb': { download_bytes: 1_200_000_000, disk_bytes: 1_500_000_000 },
            },
            download_mbit_s: 100,
          },
        }),
        202,
      ),
    );
    render();
    await until(() => q('recommendation') !== null, 'the recommendation');

    expect(q('profile-download-cpu-16gb')!.textContent).toContain('download 3.9 GB');
    expect(q('profile-download-cpu-16gb')!.textContent).toContain('about 4.9 GB free advised');
    expect(q('profile-download-cpu-16gb')!.textContent).toContain('6 min at 100 Mbit/s');
    expect(q('profile-download-cpu-8gb')!.textContent).toContain('download 1.2 GB');

    await click('confirm-profile');
    await until(() => step() === 'models', 'the models step');
    await click('download');
    const note = q('size-note')!.textContent!;
    expect(note).toContain('about 3.9 GB');
    expect(note).toContain('about 4.9 GB free');
    expect(note).not.toContain('Known limitation');
  });

  it('moves the focus to the heading of a new step', async () => {
    gateway.status(status());
    await throughHardware();
    await until(() => document.activeElement?.id === 'setup-step-heading', 'the focus');

    expect(document.activeElement?.textContent).toContain('Install the models');
  });

  /* ---- models ---------------------------------------------------------------------- */

  it('downloads only after a confirmation that names the network hosts', async () => {
    gateway.status(status());
    await throughHardware('cpu-8gb');

    await click('download');
    expect(gateway.count('POST /api/setup/models/download')).toBe(0);
    const confirm = q('network-confirm')!;
    expect(q('network-hosts')!.textContent).toContain('huggingface.co');
    expect(q('network-hosts')!.textContent).toContain(
      'a fixed list of Hugging Face download servers',
    );
    expect(q('network-hosts')!.textContent).not.toContain('ending in');
    expect(q('size-note')!.textContent).toContain('sizes appear in the progress');

    // Cancel takes the confirmation away without a request.
    await click('download-cancel');
    expect(q('network-confirm')).toBeNull();
    expect(confirm.isConnected).toBe(false);
    expect(gateway.count('POST /api/setup/models/download')).toBe(0);

    gateway.on(
      'POST /api/setup/models/download',
      ok({ id: 'dl-1', kind: 'download-models', state: 'running' }, 202),
    );
    gateway.on(
      'GET /api/setup/jobs/dl-1',
      ok(job({ id: 'dl-1', kind: 'download-models', progress: progress() })),
    );
    await click('download');
    await click('download-confirm');

    const [download] = gateway.calls.filter((c) => c.path === '/api/setup/models/download');
    expect(download?.body).toEqual({
      profileId: 'cpu-8gb',
      acceptLicenses: [],
      confirmNetwork: true,
    });
    await until(() => q('job-bytes') !== null, 'the progress');
    expect(q('job-step')!.textContent).toContain('Step 1 of 3:');
    expect(q('job-step-text')!.textContent).toBe('download the models');
    expect(q('job-file')!.textContent).toBe('qwen-q4.gguf');
    expect(q('job-bytes')!.textContent).toContain('1.5 GB of 3.0 GB');
    expect(q('job-bytes')!.textContent).toContain('25 MB/s');
    expect(q('job-bytes')!.textContent).toContain('about 1:00 left');
    expect(q<HTMLProgressElement>('job-bar')!.value).toBe(50);
    expect(q('job-step')!.getAttribute('aria-live')).toBe('polite');
    expect(localStorage.getItem(SETUP_JOB_STORAGE_KEY)).toBe('dl-1');

    // The job ends: polling it stops, the id is forgotten, the status moves on.
    gateway.on(
      'GET /api/setup/jobs/dl-1',
      ok(job({ id: 'dl-1', kind: 'download-models', state: 'succeeded' })),
    );
    gateway.status(ready());
    await until(() => step() === 'branding', 'the branding step');
    const polls = gateway.count('GET /api/setup/jobs/dl-1');
    await sleep(JOB_MS * 5);

    expect(gateway.count('GET /api/setup/jobs/dl-1')).toBe(polls);
    expect(localStorage.getItem(SETUP_JOB_STORAGE_KEY)).toBeNull();
  });

  it('checks a pack path before sending it and shows the gateway reason', async () => {
    gateway.status(status());
    await throughHardware();

    await click('pack-import');
    expect(q('pack-error')!.textContent).toContain('Type the full path.');
    expect(gateway.count('POST /api/setup/models/import')).toBe(0);

    gateway.on('POST /api/setup/models/import', {
      status: 400,
      body: {
        statusCode: 400,
        code: 'invalid',
        message: 'Invalid setup request: path',
        fieldErrors: { path: 'must be an absolute path' },
      },
    });
    type('pack-path', 'models.zip');
    await click('pack-import');
    await until(
      () => q('pack-error')?.textContent?.includes('Type the full path, starting') === true,
      'the reason',
    );

    const [request] = gateway.calls.filter((c) => c.path === '/api/setup/models/import');
    expect(request?.body).toEqual({ profileId: 'cpu-16gb', path: 'models.zip' });
    expect(q('action-error')!.textContent).toContain('Polder AI refused this request.');
    expect(q('action-error-message')).toBeNull();
  });

  it.each([
    [
      'en',
      'must not start or end with white space',
      'This path must not start or end with a space.',
    ],
    [
      'nl',
      'must not start or end with white space',
      'Dit pad mag niet met een spatie beginnen of eindigen.',
    ],
    [
      'nl',
      'must be an absolute path',
      'Typ het volledige pad, beginnend met de stationsletter of met /.',
    ],
    [
      'nl',
      'a reason a newer gateway words differently',
      'Dit pad kan niet worden gebruikt. Controleer of dit het volledige pad op deze computer is.',
    ],
  ] as const)(
    'says why a folder is refused, in %s, for the reason %j',
    async (lang, reason, text) => {
      gateway.status(running());
      gateway.on('POST /api/setup/folder', {
        status: 400,
        body: {
          statusCode: 400,
          code: 'invalid',
          message: 'Invalid setup request: path',
          fieldErrors: { path: reason },
        },
      });
      render();
      TestBed.inject(LanguageService).set(lang);
      await until(() => step() === 'finished', 'the finished view');

      type('folder-path', '/Users/Shared/Documents ');
      await click('folder-set');
      await until(() => q('folder-error') !== null, 'the reason');

      expect(q('folder-error')!.textContent).toBe(text);
      expect(el().textContent).not.toContain('Invalid setup request');
      expect(el().textContent).not.toContain(reason);
    },
  );

  it('lists the model packs it finds, and choosing one fills the path for the usual import', async () => {
    gateway.status(status());
    gateway.on(
      'POST /api/setup/models/find-packs',
      ok(
        job({
          id: 'fp-1',
          kind: 'find-packs',
          state: 'succeeded',
          result: { packs: [PACK_OTHER, PACK_MATCH] },
        }),
        202,
      ),
    );
    await throughHardware();
    await until(() => q('found-packs') !== null, 'the found packs');

    expect(q('found-packs')!.querySelector('legend')!.textContent).toContain(
      'Model packs found on this computer',
    );
    const texts = (id: string) =>
      [...el().querySelectorAll(`[data-testid="${id}"]`)].map((n) => n.textContent?.trim());
    expect(texts('found-pack-name')).toEqual([
      'polder-models-cpu-8gb.zip',
      'polder-models-cpu-16gb.zip',
    ]);
    expect(texts('found-pack-details')[0]).toContain('/Users/example/Downloads');
    expect(texts('found-pack-details')[0]).toContain('2.5 GB');
    expect(texts('found-pack-details')[1]).toContain('4.2 GB');
    expect(texts('found-pack-details')[1]).toContain('2026');
    // Only the pack for the confirmed profile is marked.
    const matches = el().querySelectorAll('[data-testid="found-pack-match"]');
    expect(matches).toHaveLength(1);
    expect(matches[0]!.closest('label')!.querySelector('input')!.value).toBe(PACK_MATCH.path);
    expect(q('pack-none')).toBeNull();
    expect(q('action-error')).toBeNull();

    q<HTMLInputElement>('found-pack-1')!.click();
    fixture!.detectChanges();
    expect(q<HTMLInputElement>('pack-path')!.value).toBe(PACK_MATCH.path);
    expect(q<HTMLInputElement>('found-pack-1')!.checked).toBe(true);
    expect(gateway.count('POST /api/setup/models/import')).toBe(0);

    gateway.on(
      'POST /api/setup/models/import',
      ok({ id: 'im-1', kind: 'import-pack', state: 'running' }, 202),
    );
    gateway.on(
      'GET /api/setup/jobs/im-1',
      ok(job({ id: 'im-1', kind: 'import-pack', progress: progress({ step: 'check the pack' }) })),
    );
    await click('pack-import');
    await until(() => q('job-import-pack') !== null, 'the import progress');

    const [request] = gateway.calls.filter((c) => c.path === '/api/setup/models/import');
    expect(request?.body).toEqual({ profileId: 'cpu-16gb', path: PACK_MATCH.path });
    expect(localStorage.getItem(SETUP_JOB_STORAGE_KEY)).toBe('im-1');
    expect(gateway.count('POST /api/setup/models/find-packs')).toBe(1);
  });

  it('searches quietly, says when it found nothing, and searches again on request', async () => {
    gateway.status(status());
    let started = 0;
    let polls = 0;
    gateway.on('POST /api/setup/models/find-packs', () =>
      ok(job({ id: `fp-${++started}`, kind: 'find-packs', state: 'running' }), 202),
    );
    gateway.on('GET /api/setup/jobs/fp-1', () =>
      ++polls < 4
        ? ok(job({ id: 'fp-1', kind: 'find-packs' }))
        : ok(job({ id: 'fp-1', kind: 'find-packs', state: 'succeeded', result: { packs: [] } })),
    );
    gateway.on(
      'GET /api/setup/jobs/fp-2',
      ok(
        job({
          id: 'fp-2',
          kind: 'find-packs',
          state: 'succeeded',
          result: { packs: [PACK_MATCH] },
        }),
      ),
    );
    await throughHardware();

    await until(() => q('pack-search')?.getAttribute('data-state') === 'searching', 'the search');
    expect(q('pack-search-status')!.textContent).toContain('Searching for model packs');
    expect(q('pack-search-status')!.getAttribute('role')).toBe('status');
    expect(q<HTMLButtonElement>('pack-search-again')!.disabled).toBe(true);

    await until(() => q('pack-none') !== null, 'nothing found');
    expect(q('pack-none')!.textContent).toContain(
      'No model packs found in Downloads, Desktop, or the Polder folder.',
    );
    expect(q('found-packs')).toBeNull();
    expect(q('pack-path')).not.toBeNull();
    expect(q('action-error')).toBeNull();
    // The search does not follow the job as the step's job.
    expect(localStorage.getItem(SETUP_JOB_STORAGE_KEY)).toBeNull();
    expect(q('job-find-packs')).toBeNull();
    const firstPolls = gateway.count('GET /api/setup/jobs/fp-1');

    await click('pack-search-again');
    await until(() => q('found-packs') !== null, 'the pack of the second search');

    expect(gateway.count('POST /api/setup/models/find-packs')).toBe(2);
    expect(q('pack-none')).toBeNull();
    await sleep(JOB_MS * 4);
    expect(gateway.count('GET /api/setup/jobs/fp-1')).toBe(firstPolls);
  });

  it('shows only the path field, without an error, when run-all cannot search (older run-all)', async () => {
    gateway.status(status());
    gateway.on('POST /api/setup/models/find-packs', {
      status: 400,
      body: { statusCode: 400, code: 'invalid', message: "unknown job kind 'find-packs'" },
    });
    await throughHardware();
    await until(() => gateway.count('POST /api/setup/models/find-packs') === 1, 'the search');
    await sleep(JOB_MS * 3);
    fixture!.detectChanges();

    expect(q('pack-search')).toBeNull();
    expect(q('found-packs')).toBeNull();
    expect(q('pack-search-again')).toBeNull();
    expect(q('action-error')).toBeNull();
    expect(el().querySelector('[role="alert"]')).toBeNull();
    expect(q('pack-path')).not.toBeNull();
    const hint = el().querySelector('#pack-hint')!.textContent!;
    expect(hint).toContain('"Copy as Pathname"');
    expect(hint).toContain('"Copy as path"');

    // The typed path imports as it always did.
    gateway.on(
      'POST /api/setup/models/import',
      ok({ id: 'im-2', kind: 'import-pack', state: 'running' }, 202),
    );
    gateway.on('GET /api/setup/jobs/im-2', ok(job({ id: 'im-2', kind: 'import-pack' })));
    type('pack-path', PACK_OTHER.path);
    await click('pack-import');
    const [request] = gateway.calls.filter((c) => c.path === '/api/setup/models/import');
    expect(request?.body).toEqual({ profileId: 'cpu-16gb', path: PACK_OTHER.path });
  });

  it('gives up a search that runs too long, quietly, and cancels its job', async () => {
    packSearchMax = JOB_MS * 3;
    gateway.status(status());
    gateway.on(
      'POST /api/setup/models/find-packs',
      ok(job({ id: 'fp-9', kind: 'find-packs' }), 202),
    );
    gateway.on('GET /api/setup/jobs/fp-9', ok(job({ id: 'fp-9', kind: 'find-packs' })));
    gateway.on(
      'POST /api/setup/jobs/fp-9/cancel',
      ok(job({ id: 'fp-9', kind: 'find-packs', state: 'cancelled' })),
    );
    await throughHardware();

    await until(() => gateway.count('POST /api/setup/jobs/fp-9/cancel') === 1, 'the cancel');
    await until(() => q('pack-search')?.getAttribute('data-state') === 'failed', 'the failure');
    expect(q('action-error')).toBeNull();
    expect(el().querySelector('[role="alert"]')).toBeNull();
    expect(q<HTMLButtonElement>('pack-search-again')!.disabled).toBe(false);
    const polls = gateway.count('GET /api/setup/jobs/fp-9');
    await sleep(JOB_MS * 4);
    expect(gateway.count('GET /api/setup/jobs/fp-9')).toBe(polls);
  });

  it('cancels a running search when the step or the page goes', async () => {
    gateway.status(status());
    const searchRuns = (id: string): void => {
      gateway.on('POST /api/setup/models/find-packs', ok(job({ id, kind: 'find-packs' }), 202));
      gateway.on(`GET /api/setup/jobs/${id}`, ok(job({ id, kind: 'find-packs' })));
      gateway.on(
        `POST /api/setup/jobs/${id}/cancel`,
        ok(job({ id, kind: 'find-packs', state: 'cancelled' })),
      );
    };
    searchRuns('fp-4');
    await throughHardware();
    await until(() => gateway.count('GET /api/setup/jobs/fp-4') > 0, 'the search');
    expect(gateway.count('POST /api/setup/jobs/fp-4/cancel')).toBe(0);

    await click('models-back');
    await until(() => step() === 'hardware', 'the hardware step');
    await until(() => gateway.count('POST /api/setup/jobs/fp-4/cancel') === 1, 'the cancel');
    expect(q('action-error')).toBeNull();

    // Back in the models step a new search starts; the page goes while it runs.
    searchRuns('fp-5');
    await click('confirm-profile');
    await until(() => gateway.count('GET /api/setup/jobs/fp-5') > 0, 'the second search');
    fixture!.destroy();
    for (let i = 0; i < 100 && gateway.count('POST /api/setup/jobs/fp-5/cancel') === 0; i++) {
      await sleep(5);
    }
    expect(gateway.count('POST /api/setup/jobs/fp-5/cancel')).toBe(1);
    expect(gateway.count('POST /api/setup/jobs/fp-4/cancel')).toBe(1);
  });

  it('keeps a failed search quiet and lets the admin search again', async () => {
    gateway.status(status());
    gateway.on('POST /api/setup/models/find-packs', {
      status: 409,
      body: {
        statusCode: 409,
        code: 'busy',
        message: 'another setup job runs (download-models, ab12)',
      },
    });
    await throughHardware();
    await until(() => q('pack-search')?.getAttribute('data-state') === 'failed', 'the failure');

    expect(q('action-error')).toBeNull();
    expect(q('pack-none')).toBeNull();
    expect(q<HTMLButtonElement>('pack-search-again')!.disabled).toBe(false);

    gateway.on(
      'POST /api/setup/models/find-packs',
      ok(
        job({
          id: 'fp-3',
          kind: 'find-packs',
          state: 'succeeded',
          result: { packs: [PACK_OTHER] },
        }),
        202,
      ),
    );
    await click('pack-search-again');
    await until(() => q('found-packs') !== null, 'the found pack');
    expect(q('found-pack-match')).toBeNull();
  });

  it('waits for a running setup job before it searches, and searches once that job ended', async () => {
    gateway.status(
      status({ state: 'configs-missing', profile: { recorded: true, id: 'cpu-16gb' } }),
    );
    localStorage.setItem(SETUP_JOB_STORAGE_KEY, 'dl-5');
    // The status answers before the followed job does: the page knows a job id, not yet
    // that the job runs, and must not search meanwhile.
    const fetchNow = globalThis.fetch;
    let firstJobPoll = true;
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      if (firstJobPoll && String(input).includes('/api/setup/jobs/dl-5')) {
        firstJobPoll = false;
        await sleep(STATUS_MS * 2);
      }
      return fetchNow(input, init);
    }) as typeof fetch;
    let ended = false;
    gateway.on('GET /api/setup/jobs/dl-5', () =>
      ok(
        job({
          id: 'dl-5',
          kind: 'download-models',
          state: ended ? 'failed' : 'running',
          progress: progress(),
          error: ended ? 'checksum mismatch' : null,
        }),
      ),
    );
    gateway.on(
      'POST /api/setup/models/find-packs',
      ok(
        job({
          id: 'fp-1',
          kind: 'find-packs',
          state: 'succeeded',
          result: { packs: [PACK_MATCH] },
        }),
        202,
      ),
    );
    render();
    await until(() => q('job-bytes') !== null, 'the running download');
    await sleep(JOB_MS * 3);

    expect(gateway.count('POST /api/setup/models/find-packs')).toBe(0);

    ended = true;
    await until(() => q('found-packs') !== null, 'the search after the job');
    expect(gateway.count('POST /api/setup/models/find-packs')).toBe(1);
    expect(q('job-error-text')!.textContent).toBe('checksum mismatch');
  });

  it('shows how to change things later when a download is refused after setup', async () => {
    let setUp = false;
    gateway.status(() => (setUp ? running() : status()));
    await throughHardware();
    gateway.on('POST /api/setup/models/download', () => {
      setUp = true;
      return {
        status: 409,
        body: {
          statusCode: 409,
          code: 'busy',
          message:
            'Polder is set up already; run `python3 tools/setup.py` to change the profile or the models',
        },
      };
    });

    await click('download');
    await click('download-confirm');
    await until(() => step() === 'finished', 'the finished view');

    expect(q('action-error-message')!.textContent).toContain('Polder is set up already');
    expect(q('set-up-already')).not.toBeNull();
    expect(q('change-later')!.textContent).toContain('Administration → Settings');
  });

  it('installs the missing model of the recorded profile in a running Polder (#422)', async () => {
    // apple-silicon-32gb recorded under beta.3; beta.4 gave it a model that is not on disk.
    const inferenceDown = READY_SERVICES.map((s) =>
      s.name === 'inference' ? { ...s, state: 'stays down', health: 'down' as const } : s,
    );
    let phase: 'missing' | 'reloading' | 'reloaded' | 'answering' = 'missing';
    gateway.status(() => {
      if (phase === 'missing') {
        return running({
          state: 'models-missing',
          profile: { recorded: true, id: 'apple-silicon-32gb' },
          models: { verified: false, missing: ['Qwen3.5-9B-Q4_K_M.gguf'] },
          indexStarted: true,
          services: inferenceDown,
        });
      }
      const state = phase === 'reloading' ? 'running' : 'succeeded';
      return running({
        profile: { recorded: true, id: 'apple-silicon-32gb' },
        indexStarted: true,
        reload: { state, profile: null, error: null, startedAt: null, endedAt: null },
        services: phase === 'answering' ? READY_SERVICES : inferenceDown,
      });
    });
    gateway.on('POST /api/setup/models/find-packs', ok(job({ kind: 'find-packs' }), 202));
    render();

    await until(() => step() === 'models', 'the models step, not "set up"');
    expect(q('models-profile')!.textContent).toBe('apple-silicon-32gb');
    expect(q('models-repair')!.textContent).toContain('uses another model for this profile');
    expect(q('models-missing')!.textContent).toBe('Qwen3.5-9B-Q4_K_M.gguf');
    expect(q('models-back')).toBeNull();
    expect(gateway.count('POST /api/setup/hardware')).toBe(0);

    gateway.on(
      'POST /api/setup/models/download',
      ok({ id: 'dl-1', kind: 'download-models', state: 'running' }, 202),
    );
    gateway.on(
      'GET /api/setup/jobs/dl-1',
      ok(job({ id: 'dl-1', kind: 'download-models', progress: progress() })),
    );
    await click('download');
    await click('download-confirm');
    const [download] = gateway.calls.filter((c) => c.path === '/api/setup/models/download');
    expect(download?.body).toEqual({
      profileId: 'apple-silicon-32gb',
      acceptLicenses: [],
      confirmNetwork: true,
    });
    await until(() => q('job-bytes') !== null, 'the progress');

    // The job ends; run-all restarts the services by itself (no POST /finish from the page).
    phase = 'reloading';
    gateway.on(
      'GET /api/setup/jobs/dl-1',
      ok(job({ id: 'dl-1', kind: 'download-models', state: 'succeeded' })),
    );
    await until(() => step() === 'finish', 'the services restarting');
    expect(q('services')).not.toBeNull();
    phase = 'reloaded';
    await sleep(STATUS_MS * 3);
    fixture!.detectChanges();
    expect(step()).toBe('finish');
    phase = 'answering';
    await until(() => step() === 'finished', 'set up again');
    expect(gateway.count('POST /api/setup/finish')).toBe(0);
  });

  it('says to restart Polder when the services did not restart after the models (#422)', async () => {
    gateway.status(
      running({
        indexStarted: true,
        reload: {
          state: 'failed',
          profile: null,
          error: 'no profile is recorded yet',
          startedAt: null,
          endedAt: null,
        },
      }),
    );
    render();

    await until(() => q('reload-failed') !== null, 'the reload failure');
    expect(step()).toBe('finish');
    expect(q('reload-failed')!.textContent).toContain('no profile is recorded yet');
    expect(q('reload-failed')!.textContent).toContain('The models are installed. Stop Polder AI');
  });

  /* ---- server texts are text ------------------------------------------------------- */

  it('renders every server text as plain text, never as HTML', async () => {
    gateway.status(status({ problem: HTML }));
    gateway.on('POST /api/setup/hardware', ok(job({ state: 'succeeded', result: HARDWARE }), 202));
    localStorage.setItem(SETUP_JOB_STORAGE_KEY, 'dl-9');
    gateway.on(
      'GET /api/setup/jobs/dl-9',
      ok(
        job({
          id: 'dl-9',
          kind: 'download-models',
          state: 'running',
          progress: progress({ step: HTML, file: HTML, model: HTML }),
        }),
      ),
    );
    render();
    await until(() => q('job-file') !== null, 'the job');

    expect(q('job-step-text')!.textContent).toBe(HTML);
    expect(q('job-file')!.textContent).toBe(HTML);
    expect(q('status-problem')!.textContent).toContain(HTML);

    gateway.on(
      'GET /api/setup/jobs/dl-9',
      ok(job({ id: 'dl-9', kind: 'download-models', state: 'failed', error: HTML })),
    );
    gateway.on('POST /api/setup/models/download', {
      status: 409,
      body: { statusCode: 409, code: 'busy', message: HTML },
    });
    await until(() => step() === 'hardware' || step() === 'models', 'the flow');
    await click('confirm-profile');
    await until(() => q('job-error-text') !== null, 'the job error');
    expect(q('job-error-text')!.textContent).toBe(HTML);
    await click('download');
    await click('download-confirm');
    await until(() => q('action-error-message') !== null, 'the refusal');
    expect(q('action-error-message')!.textContent).toBe(HTML);

    for (const tag of ['img', 'b', 'script']) {
      expect(el().querySelector(tag), tag).toBeNull();
    }
  });

  it("says run-all's refusal of a request in Dutch from its code, without the English text (#261)", async () => {
    localStorage.setItem(LANG_STORAGE_KEY, 'nl');
    gateway.status(status());
    await throughHardware();
    gateway.on('POST /api/setup/models/download', {
      status: 400,
      body: {
        statusCode: 400,
        error: 'Bad Request',
        code: 'invalid',
        message: "no profile 'nope' in profiles/",
        reasonCode: 'profile_unknown',
        reasonParams: { profile: 'nope' },
      },
    });
    TestBed.inject(TranslocoService).setActiveLang('nl');
    await click('download');
    await click('download-confirm');
    await until(() => q('action-error-message') !== null, 'the refusal');

    expect(q('action-error-message')!.textContent!.trim()).toBe(
      'Er is geen profiel nope in deze installatie.',
    );
  });

  it('shows the English refusal of an older run-all, and of a code it does not know (#261)', async () => {
    gateway.status(status());
    await throughHardware();
    gateway.on('POST /api/setup/models/download', {
      status: 400,
      body: {
        statusCode: 400,
        error: 'Bad Request',
        code: 'invalid',
        message: 'something only a newer run-all says',
        reasonCode: 'from_a_newer_server',
        reasonParams: {},
      },
    });
    await click('download');
    await click('download-confirm');
    await until(() => q('action-error-message') !== null, 'the refusal');

    expect(q('action-error-message')!.textContent!.trim()).toBe(
      'something only a newer run-all says',
    );
  });

  /* ---- branding and folder --------------------------------------------------------- */

  it('keeps folder warnings on screen until the admin continues', async () => {
    let folderSet = false;
    gateway.status(() =>
      folderSet ? ready({ folder: { state: 'set', path: '\\\\nas\\docs' } }) : ready(),
    );
    gateway.on('GET /api/settings', {
      status: 503,
      body: { statusCode: 503 },
    });
    render();
    await until(() => step() === 'branding', 'the branding step');
    await click('branding-skip');
    await until(() => step() === 'folder', 'the folder step');
    expect(q('folder-current')!.textContent).toContain('/srv/polder/sample');

    gateway.on('POST /api/setup/folder', () => {
      folderSet = true;
      return ok({ id: 'fs-1', kind: 'filesystem-root', state: 'running' }, 202);
    });
    gateway.on(
      'GET /api/setup/jobs/fs-1',
      ok(
        job({
          id: 'fs-1',
          kind: 'filesystem-root',
          state: 'succeeded',
          result: {
            config: 'c',
            root: '\\\\nas\\docs',
            warnings: ['\\\\nas\\docs is on a network share'],
          },
        }),
      ),
    );
    type('folder-path', '\\\\nas\\docs');
    await click('folder-set');
    await until(() => q('folder-warning') !== null, 'the warning');

    const [request] = gateway.calls.filter((c) => c.path === '/api/setup/folder');
    expect(request?.body).toEqual({ path: '\\\\nas\\docs' });
    expect(step()).toBe('folder');
    expect(q('folder-warning')!.textContent).toContain('network share');

    await click('folder-continue');
    await until(() => step() === 'finish', 'the finish step');
    expect(q('summary-folder')!.textContent).toBe('\\\\nas\\docs');
  });

  it('says a refused folder in Dutch, and clears the failed job on the next attempt (#261)', async () => {
    localStorage.setItem(LANG_STORAGE_KEY, 'nl');
    gateway.status(ready());
    gateway.on('GET /api/settings', { status: 503, body: { statusCode: 503 } });
    render();
    TestBed.inject(TranslocoService).setActiveLang('nl');
    await until(() => step() === 'branding', 'the branding step');
    await click('branding-skip');
    await until(() => step() === 'folder', 'the folder step');

    gateway.on(
      'POST /api/setup/folder',
      ok({ id: 'fs-9', kind: 'filesystem-root', state: 'running' }, 202),
    );
    gateway.on(
      'GET /api/setup/jobs/fs-9',
      ok(
        job({
          id: 'fs-9',
          kind: 'filesystem-root',
          state: 'failed',
          progress: progress({
            step: 'filesystem-root',
            step_index: 1,
            steps: 1,
            file: null,
            bytes: null,
          }),
          error: 'filesystem-root: /Users/example/gone does not exist',
          errorCode: 'folder_missing',
          errorParams: { path: '/Users/example/gone' },
        }),
      ),
    );
    type('folder-path', '/Users/example/gone');
    await click('folder-set');
    await until(() => q('job-error-text') !== null, 'the job error');
    const shown = q('job-error-text')!.textContent!.trim();
    expect(shown).toBe(
      '/Users/example/gone bestaat niet. Controleer het pad en probeer het opnieuw.',
    );
    expect(shown).not.toContain('filesystem-root');

    // The next attempt is refused by the gateway: only its reason shows, not the old job.
    gateway.on('POST /api/setup/folder', {
      status: 400,
      body: {
        statusCode: 400,
        error: 'Bad Request',
        code: 'invalid',
        message: 'Invalid setup request: path',
        fieldErrors: { path: 'must be an absolute path' },
      },
    });
    type('folder-path', 'relative');
    await click('folder-set');
    await until(() => q('folder-error') !== null, 'the field error');
    expect(q('job-error')).toBeNull();
  });

  it('shows a folder share warning in Dutch when run-all sends its code (#261)', async () => {
    localStorage.setItem(LANG_STORAGE_KEY, 'nl');
    gateway.status(ready());
    gateway.on('GET /api/settings', { status: 503, body: { statusCode: 503 } });
    render();
    TestBed.inject(TranslocoService).setActiveLang('nl');
    await until(() => step() === 'branding', 'the branding step');
    await click('branding-skip');
    await until(() => step() === 'folder', 'the folder step');
    gateway.on(
      'POST /api/setup/folder',
      ok({ id: 'fs-8', kind: 'filesystem-root', state: 'running' }, 202),
    );
    gateway.on(
      'GET /api/setup/jobs/fs-8',
      ok(
        job({
          id: 'fs-8',
          kind: 'filesystem-root',
          state: 'succeeded',
          result: {
            config: 'c',
            root: '//nas.example.test/docs',
            warnings: ['//nas.example.test/docs is on a network share'],
            warning_details: [
              {
                code: 'folder_on_share',
                params: { path: '//nas.example.test/docs' },
                text: '//nas.example.test/docs is on a network share',
              },
            ],
          },
        }),
      ),
    );
    type('folder-path', '//nas.example.test/docs');
    await click('folder-set');
    await until(() => q('folder-warning') !== null, 'the warning');
    expect(q('folder-warning')!.textContent!.trim()).toBe(
      '//nas.example.test/docs staat op een netwerkshare: indexeren gaat trager en stopt zolang de share niet bereikbaar is.',
    );
  });

  it('sends a model pack path pasted with quotes (Windows "Copy as path") without them', async () => {
    gateway.status(status());
    await throughHardware();
    gateway.on(
      'POST /api/setup/models/import',
      ok({ id: 'im-3', kind: 'import-pack', state: 'running' }, 202),
    );
    gateway.on('GET /api/setup/jobs/im-3', ok(job({ id: 'im-3', kind: 'import-pack' })));

    type('pack-path', '"/Users/Shared/polder-models.zip"');
    await click('pack-import');
    await until(() => gateway.count('POST /api/setup/models/import') === 1, 'the import request');

    const [request] = gateway.calls.filter((c) => c.path === '/api/setup/models/import');
    expect(request?.body).toEqual({
      profileId: 'cpu-16gb',
      path: '/Users/Shared/polder-models.zip',
    });
  });

  it('sends a folder path pasted with quotes (Windows "Copy as path") without them', async () => {
    let folderSet = false;
    gateway.status(() =>
      folderSet ? ready({ folder: { state: 'set', path: '\\\\nas.example.test\\docs' } }) : ready(),
    );
    gateway.on('GET /api/settings', {
      status: 503,
      body: { statusCode: 503 },
    });
    render();
    await until(() => step() === 'branding', 'the branding step');
    await click('branding-skip');
    await until(() => step() === 'folder', 'the folder step');
    expect(q('folder-copy-hint')).not.toBeNull();

    gateway.on('POST /api/setup/folder', () => {
      folderSet = true;
      return ok({ id: 'fs-1', kind: 'filesystem-root', state: 'running' }, 202);
    });
    gateway.on(
      'GET /api/setup/jobs/fs-1',
      ok(
        job({
          id: 'fs-1',
          kind: 'filesystem-root',
          state: 'succeeded',
          result: { config: 'c', root: '\\\\nas.example.test\\docs' },
        }),
      ),
    );
    type('folder-path', '"\\\\nas.example.test\\docs"');
    await click('folder-set');
    await until(() => folderSet, 'the folder request');

    const [request] = gateway.calls.filter((c) => c.path === '/api/setup/folder');
    expect(request?.body).toEqual({ path: '\\\\nas.example.test\\docs' });
  });

  it('points to the LibreOffice opt-in in Administration from the folder step, without switching it on (#239)', async () => {
    gateway.status(ready());
    gateway.on('GET /api/settings', {
      status: 503,
      body: { statusCode: 503 },
    });
    render();
    rename('AcmeGPT');
    await until(() => step() === 'branding', 'the branding step');
    await click('branding-skip');
    await until(() => step() === 'folder', 'the folder step');

    const line = () => q('folder-office')!.textContent ?? '';
    expect(line()).toContain('AcmeGPT reads older Word and Excel files (.doc, .xls)');
    expect(line()).toContain('Administration > Settings > Older Office files');
    expect(line()).toContain('not on Windows');
    expect(line()).toContain('AcmeGPT does not switch it on by itself.');

    TestBed.inject(TranslocoService).setActiveLang('nl');
    fixture!.detectChanges();
    expect(line()).toContain('AcmeGPT leest oudere Word- en Excel-bestanden (.doc, .xls)');
    expect(line()).toContain('Beheer > Instellingen > Oudere Office-bestanden');
    expect(line()).toContain('niet op Windows');

    // The line about scans (#472), next to it.
    const ocr = () => q('folder-ocr')!.textContent ?? '';
    expect(ocr()).toContain('AcmeGPT kan ook gescande documenten lezen (OCR)');
    TestBed.inject(TranslocoService).setActiveLang('en');
    fixture!.detectChanges();
    expect(ocr()).toContain('Administration > Settings > Read scanned documents (OCR)');

    // The line only informs: the wizard neither searches for LibreOffice nor switches it on.
    expect(gateway.calls.some((c) => c.path.startsWith('/api/setup/libreoffice'))).toBe(false);
  });

  it.each([
    [
      'the user folder set by the environment',
      { state: 'sample', path: '/srv/example/docs', fromEnv: true },
      '/srv/example/docs',
      '(set by POLDER_FILESYSTEM_ROOT)',
    ],
    [
      'the sample documents at their path',
      { state: 'sample', path: '/srv/polder/sample' },
      '/srv/polder/sample',
      '(the sample documents)',
    ],
  ] as const)('labels a sample-state folder: %s', async (_label, folder, path, label) => {
    gateway.status(ready({ folder }));
    gateway.on('GET /api/settings', { status: 503, body: { statusCode: 503 } });
    render();
    await until(() => step() === 'branding', 'the branding step');
    await click('branding-skip');
    await until(() => step() === 'folder', 'the folder step');

    const current = q('folder-current')!;
    expect(current.querySelector('code')!.textContent).toBe(path);
    expect(current.querySelector('.muted')!.textContent).toBe(label);

    await click('folder-keep');
    await until(() => step() === 'finish', 'the finish step');
    const summary = q('summary-folder')!.closest('dd')!;
    expect(q('summary-folder')!.textContent).toBe(path);
    expect(summary.querySelector('.muted')!.textContent).toBe(label);
  });

  it.each([
    ['the sample documents', { state: 'sample', path: null }, 'the sample documents'],
    [
      'a folder the environment sets',
      { state: 'sample', path: null, fromEnv: true },
      'the folder set by POLDER_FILESYSTEM_ROOT',
    ],
  ] as const)(
    'shows words, not an empty path, for %s without a path',
    async (_l, folder, words) => {
      gateway.status(ready({ folder }));
      gateway.on('GET /api/settings', { status: 503, body: { statusCode: 503 } });
      render();
      await until(() => step() === 'branding', 'the branding step');
      await click('branding-skip');
      await until(() => step() === 'folder', 'the folder step');

      const current = q('folder-current')!;
      expect(current.textContent).toContain('Now:');
      expect(current.textContent).toContain(words);
      expect(current.querySelector('code')).toBeNull();
      expect(current.querySelector('.muted')).toBeNull();

      await click('folder-keep');
      await until(() => step() === 'finish', 'the finish step');
      const summary = q('summary-folder')!;
      expect(summary.textContent).toBe(words);
      expect(summary.closest('dd')!.querySelector('code[data-testid="summary-folder"]')).toBeNull();
      expect(summary.closest('dd')!.querySelector('.muted')).toBeNull();
    },
  );

  it('says to restart Polder after a folder change outside setup mode', async () => {
    gateway.status(running());
    gateway.on(
      'POST /api/setup/folder',
      ok({ id: 'fs-2', kind: 'filesystem-root', state: 'running' }, 202),
    );
    gateway.on(
      'GET /api/setup/jobs/fs-2',
      ok(
        job({
          id: 'fs-2',
          kind: 'filesystem-root',
          state: 'succeeded',
          result: { config: 'c', root: '/docs' },
        }),
      ),
    );
    render();
    await until(() => step() === 'finished', 'the finished view');

    type('folder-path', '/Users/Shared/Documents');
    await click('folder-set');
    await until(() => q('restart-note') !== null, 'the restart note');

    expect(q('restart-note')!.textContent).toContain('Restart Polder AI');
    expect(step()).toBe('finished');
    // An older run-all restarted nothing: indexing would read the previous folder.
    expect(q<HTMLButtonElement>('index')!.disabled).toBe(true);
    expect(q('restart-first')!.textContent).toContain('Restart Polder AI first');
    expect(q('index-reads')).toBeNull();
    expect(q('applied-note')).toBeNull();
  });

  it('keeps indexing off while the folder changes, and on once run-all restarted the agent', async () => {
    let folder = '/srv/polder/sample';
    gateway.status(() => running({ folder: { state: 'set', path: folder } }));
    let fsJob = job({
      id: 'fs-3',
      kind: 'filesystem-root',
      progress: progress({ step: 'restart', step_index: 2, steps: 2, phase: null }),
    });
    gateway.on(
      'POST /api/setup/folder',
      ok({ id: 'fs-3', kind: 'filesystem-root', state: 'running' }, 202),
    );
    gateway.on('GET /api/setup/jobs/fs-3', () => ok(fsJob));
    render();
    await until(() => step() === 'finished', 'the finished view');
    expect(q('index-reads')!.textContent).toContain('/srv/polder/sample');
    expect(q<HTMLButtonElement>('index')!.disabled).toBe(false);

    type('folder-path', '/Users/Shared/Documents');
    await click('folder-set');
    await until(() => q<HTMLButtonElement>('index')!.disabled, 'indexing off during the job');

    folder = '/Users/Shared/Documents';
    fsJob = {
      ...fsJob,
      state: 'succeeded',
      result: { config: 'c', root: folder, restarted: ['filesystem-agent'] },
    };
    await until(() => q('applied-note') !== null, 'the applied note');

    expect(q('applied-note')!.textContent).toContain('Polder AI restarted its documents agent');
    expect(q('restart-note')).toBeNull();
    expect(q('restart-first')).toBeNull();
    await until(() => !q<HTMLButtonElement>('index')!.disabled, 'indexing on again');
    await until(
      () => (q('index-reads')?.textContent ?? '').includes(folder),
      'the folder the next index run reads',
    );
    expect(q('index-reads')!.textContent).toContain('The next index run reads:');
  });

  it('keeps indexing off when run-all could not restart the agent', async () => {
    gateway.status(running());
    gateway.on(
      'POST /api/setup/folder',
      ok({ id: 'fs-4', kind: 'filesystem-root', state: 'running' }, 202),
    );
    gateway.on(
      'GET /api/setup/jobs/fs-4',
      ok(
        job({
          id: 'fs-4',
          kind: 'filesystem-root',
          state: 'failed',
          progress: progress({ step: 'restart', step_index: 2, steps: 2, phase: null }),
          error: 'The folder is saved, but the documents agent did not restart: restart Polder.',
        }),
      ),
    );
    render();
    await until(() => step() === 'finished', 'the finished view');

    type('folder-path', '/Users/Shared/Documents');
    await click('folder-set');
    await until(() => q('restart-note') !== null, 'the restart note');

    expect(q<HTMLButtonElement>('index')!.disabled).toBe(true);
    expect(q('restart-first')).not.toBeNull();
    expect(q('index-reads')).toBeNull();
    expect(q('applied-note')).toBeNull();
  });

  /* ---- finish and index ------------------------------------------------------------ */

  it('finishes, waits for the services, indexes and goes to the chat', async () => {
    let phase: 'ready' | 'reloading' | 'failed' | 'starting' | 'up' = 'ready';
    gateway.status(() => {
      const folder = { state: 'set' as const, path: '/docs' };
      switch (phase) {
        case 'ready':
          return ready({ folder });
        case 'reloading':
          return ready({ folder, reload: { ...ready().reload!, state: 'running' } });
        case 'failed':
          return ready({ folder, reload: { ...ready().reload!, state: 'failed', error: HTML } });
        case 'starting':
          return running({
            folder,
            reload: { ...ready().reload!, state: 'succeeded' },
            services: READY_SERVICES.map((svc) =>
              svc.name === 'api' ? svc : { ...svc, health: 'down' as const },
            ),
          });
        case 'up':
          return running({
            folder,
            reload: { ...ready().reload!, state: 'succeeded' },
            services: READY_SERVICES,
          });
      }
    });
    gateway.on('POST /api/setup/finish', () => {
      phase = phase === 'ready' ? 'failed' : 'reloading';
      return ok({ reload: 'started' }, 202);
    });
    render();
    await until(() => step() === 'finish', 'the finish step');
    expect(q('summary-profile')!.textContent).toBe('cpu-16gb');

    // A failed reload shows run-all's reason as text and offers to try again.
    await click('finish');
    await until(() => q('reload-failed') !== null, 'the failure');
    expect(q('reload-failed')!.textContent).toContain(HTML);
    expect(el().querySelector('img')).toBeNull();

    await click('finish');
    await until(() => q('reloading') !== null, 'the reload');
    phase = 'starting';
    await until(() => q('services') !== null, 'the services');
    expect(q('services')!.textContent).toContain('starting…');
    phase = 'up';
    await until(() => step() === 'index', 'the index step');

    gateway.on('POST /api/setup/index', ok({ index: 'started' }, 202));
    await click('index');
    await until(() => step() === 'done', 'the done step');

    expect(q('done')!.textContent).toContain('You started indexing.');
    expect(el().textContent).toContain('Answers grow as documents are indexed');
    expect(q<HTMLAnchorElement>('to-chat')!.getAttribute('href')).toBe('/');
  });

  it('adds the Start menu shortcut before it finishes, when run-all offers it (#234)', async () => {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' }, startMenuShortcut: true }));
    let shortcutState: 'failed' | 'succeeded' = 'failed';
    gateway.on('POST /api/setup/start-menu-shortcut', () =>
      ok({ id: 'sm1', kind: 'start-menu-shortcut', state: 'running' }, 202),
    );
    gateway.on('GET /api/setup/jobs/sm1', () =>
      ok({
        id: 'sm1',
        kind: 'start-menu-shortcut',
        state: shortcutState,
        progress: null,
        result:
          shortcutState === 'succeeded' ? { path: '/start-menu/Polder.lnk', icon: true } : null,
        error: shortcutState === 'failed' ? HTML : null,
        startedAt: null,
        endedAt: null,
      }),
    );
    gateway.on('POST /api/setup/finish', ok({ reload: 'started' }, 202));
    render();
    await until(() => step() === 'finish', 'the finish step');
    expect(q<HTMLInputElement>('start-menu-shortcut')!.checked).toBe(true);

    // A failed shortcut stops the finish and shows run-all's reason as text.
    await click('finish');
    await until(() => q('start-menu-failed') !== null, 'the failure');
    expect(q('start-menu-failed')!.textContent).toContain(HTML);
    expect(gateway.calls.some((c) => c.path === '/api/setup/finish')).toBe(false);

    shortcutState = 'succeeded';
    await click('finish');
    await until(() => gateway.calls.some((c) => c.path === '/api/setup/finish'), 'the finish');
    const order = gateway.calls
      .map((c) => `${c.method} ${c.path}`)
      .filter(
        (key) => key === 'POST /api/setup/start-menu-shortcut' || key === 'POST /api/setup/finish',
      )
      .map((key) => key.slice('POST '.length));
    expect(order).toEqual([
      '/api/setup/start-menu-shortcut',
      '/api/setup/start-menu-shortcut',
      '/api/setup/finish',
    ]);
  });

  /* ---- the answer language (#431) ---- */

  /** The finish step of a ready install, with the settings the gateway answers. */
  async function finishStep(settings: Reply, lang: 'en' | 'nl'): Promise<void> {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' } }));
    gateway.on('GET /api/settings', settings);
    gateway.on('POST /api/setup/finish', ok({ reload: 'started' }, 202));
    render();
    TestBed.inject(LanguageService).set(lang);
    await until(() => step() === 'finish', 'the finish step');
  }

  const answerLanguage = () => q<HTMLSelectElement>('answer-language');
  const finished = () => gateway.calls.some((c) => c.path === '/api/setup/finish');
  const settingsWrites = () => gateway.calls.filter((c) => c.method === 'PUT');

  it('saves the page language as the answer language before it finishes, in a Dutch browser (#431)', async () => {
    gateway.on('PUT /api/settings', () => {
      expect(finished()).toBe(false);
      return ok(appSettings('nl', ['language']));
    });
    await finishStep(ok(appSettings('en')), 'nl');
    await until(() => answerLanguage()?.value === 'nl', 'the proposed language');
    expect(el().textContent).toContain('Taal van de antwoorden');

    await click('finish');
    await until(finished, 'the finish');
    expect(settingsWrites().map((c) => [c.path, c.body])).toEqual([
      ['/api/settings', { language: 'nl' }],
    ]);
  });

  it('writes nothing for an English browser on the shipped en (#431)', async () => {
    await finishStep(ok(appSettings('en')), 'en');
    await until(() => answerLanguage()?.value === 'en', 'the proposed language');

    await click('finish');
    await until(finished, 'the finish');
    expect(settingsWrites()).toEqual([]);
  });

  it('saves the language the admin picks instead of the proposal (#431)', async () => {
    gateway.on('PUT /api/settings', ok(appSettings('en', ['language'])));
    await finishStep(ok(appSettings('nl', ['language'])), 'nl');
    await until(() => answerLanguage()?.value === 'nl', 'the saved language');

    answerLanguage()!.value = 'en';
    answerLanguage()!.dispatchEvent(new Event('change'));
    await click('finish');
    await until(finished, 'the finish');
    expect(settingsWrites().map((c) => c.body)).toEqual([{ language: 'en' }]);
  });

  it('keeps a saved language on a new run of the wizard, whatever the page language (#431)', async () => {
    await finishStep(ok(appSettings('en', ['language'])), 'nl');
    await until(() => answerLanguage()?.value === 'en', 'the saved language');

    await click('finish');
    await until(finished, 'the finish');
    expect(settingsWrites()).toEqual([]);
  });

  it('shows the language read-only and writes nothing while settings are locked (#431)', async () => {
    await finishStep(ok(appSettings('en', [], true)), 'nl');
    await until(() => answerLanguage()?.value === 'en', 'the language that applies');
    expect(answerLanguage()!.disabled).toBe(true);

    await click('finish');
    await until(finished, 'the finish');
    expect(settingsWrites()).toEqual([]);
  });

  it('stops the finish and says why when the language is refused (#431)', async () => {
    let refuse = true;
    gateway.on('PUT /api/settings', () =>
      refuse ? { status: 503, body: { statusCode: 503 } } : ok(appSettings('nl', ['language'])),
    );
    await finishStep(ok(appSettings('en')), 'nl');
    await until(() => answerLanguage()?.value === 'nl', 'the proposed language');

    await click('finish');
    await until(() => q('answer-language-failed') !== null, 'the failure');
    expect(finished()).toBe(false);

    refuse = false;
    await click('finish');
    await until(finished, 'the finish');
    expect(settingsWrites().map((c) => c.body)).toEqual([{ language: 'nl' }, { language: 'nl' }]);
  });

  it('goes on without the language when the settings cannot be read (#431)', async () => {
    await finishStep({ status: 503, body: { statusCode: 503 } }, 'nl');
    await until(() => q('answer-language-unknown') !== null, 'the note');
    expect(answerLanguage()).toBeNull();

    await click('finish');
    await until(finished, 'the finish');
    expect(settingsWrites()).toEqual([]);
  });

  it('hints to retry or untick the box when run-all refuses the shortcut job with 409 (#234)', async () => {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' }, startMenuShortcut: true }));
    gateway.on('POST /api/setup/start-menu-shortcut', {
      status: 409,
      body: {
        statusCode: 409,
        code: 'busy',
        message: 'another setup job runs (download-models, ab12)',
      },
    });
    gateway.on('POST /api/setup/finish', ok({ reload: 'started' }, 202));
    render();
    await until(() => step() === 'finish', 'the finish step');

    await click('finish');
    await until(() => q('start-menu-busy') !== null, 'the busy hint');
    expect(q('start-menu-busy')!.textContent).toContain('another setup step is still running');
    expect(q('start-menu-busy')!.textContent).toContain('untick the box');
    // The hint replaces the generic error, and nothing is finished.
    expect(q('action-error')).toBeNull();
    expect(q('start-menu-failed')).toBeNull();
    expect(gateway.calls.some((c) => c.path === '/api/setup/finish')).toBe(false);

    // Unticking the box finishes without the shortcut and clears the hint.
    const box = q<HTMLInputElement>('start-menu-shortcut')!;
    box.checked = false;
    box.dispatchEvent(new Event('change'));
    await until(() => q('start-menu-busy') === null, 'the hint to go');
    await click('finish');
    await until(() => gateway.calls.some((c) => c.path === '/api/setup/finish'), 'the finish');
    expect(q('start-menu-busy')).toBeNull();
  });

  it('shows the normal error, not the busy hint, when the shortcut job is refused because Polder stops (#234)', async () => {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' }, startMenuShortcut: true }));
    gateway.on('POST /api/setup/start-menu-shortcut', {
      status: 409,
      body: { statusCode: 409, code: 'busy', message: 'Polder is stopping' },
    });
    render();
    await until(() => step() === 'finish', 'the finish step');

    await click('finish');
    await until(() => q('action-error') !== null, 'the error');
    expect(q('action-error-message')!.textContent).toContain('Polder is stopping');
    expect(q('start-menu-busy')).toBeNull();
    expect(gateway.calls.some((c) => c.path === '/api/setup/finish')).toBe(false);
  });

  it('finishes without the shortcut when the box is unticked or run-all does not offer it', async () => {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' }, startMenuShortcut: true }));
    gateway.on('POST /api/setup/finish', ok({ reload: 'started' }, 202));
    render();
    await until(() => step() === 'finish', 'the finish step');
    const box = q<HTMLInputElement>('start-menu-shortcut')!;
    box.checked = false;
    box.dispatchEvent(new Event('change'));
    await click('finish');
    await until(() => gateway.calls.some((c) => c.path === '/api/setup/finish'), 'the finish');
    expect(gateway.calls.some((c) => c.path === '/api/setup/start-menu-shortcut')).toBe(false);
  });

  it('tests this computer on request and shows the numbers and the advice (#313)', async () => {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' } }));
    let polls = 0;
    gateway.on('POST /api/setup/benchmark', () =>
      ok({ id: 'bm1', kind: 'benchmark', state: 'running' }, 202),
    );
    gateway.on('GET /api/setup/jobs/bm1', () => {
      polls++;
      const done = polls > 1;
      return ok({
        id: 'bm1',
        kind: 'benchmark',
        state: done ? 'succeeded' : 'running',
        progress: done
          ? null
          : { step: 'benchmark', step_index: 1, steps: 1, phase: 'loading', model: 'm.gguf' },
        result: done
          ? {
              profile: 'cpu-16gb',
              model: 'm.gguf',
              source: 'started',
              prompt_tokens: 3990,
              prompt_tok_s: 200,
              generation_tok_s: 61.5,
              ttft_s: 2.4,
              speed: 'fast',
              verdict: 'larger',
              recommended_profile: 'apple-silicon-32gb',
            }
          : null,
        error: null,
        startedAt: null,
        endedAt: null,
      });
    });
    render();
    await until(() => step() === 'finish', 'the finish step');
    expect(q('benchmark-numbers')).toBeNull();
    await click('benchmark-start');
    await until(() => q('benchmark-advice') !== null, 'the advice');
    expect(q('benchmark-numbers')!.textContent).toContain('2.4');
    expect(q('benchmark-numbers')!.textContent).toContain('61.5');
    expect(q('benchmark-numbers')!.textContent).toContain('3,990 tokens');
    // A Dutch page writes the numbers the Dutch way.
    TestBed.inject(TranslocoService).setActiveLang('nl');
    fixture!.detectChanges();
    expect(q('benchmark-numbers')!.textContent).toContain('na 2,4 s');
    expect(q('benchmark-numbers')!.textContent).toContain('61,5 tokens per seconde');
    expect(q('benchmark-numbers')!.textContent).toContain('3.990 tokens');
    expect(q('benchmark-advice')!.getAttribute('data-verdict')).toBe('larger');
    expect(q('benchmark-advice')!.textContent).toContain('apple-silicon-32gb');
    // The test only recommends: nothing else was asked of the gateway.
    const posts = gateway.calls.filter((c) => c.method === 'POST').map((c) => c.path);
    expect(posts).toEqual(['/api/setup/benchmark']);
  });

  it('shows why the computer test failed and still lets setup finish (#313)', async () => {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' } }));
    gateway.on('POST /api/setup/benchmark', () =>
      ok({ id: 'bm2', kind: 'benchmark', state: 'running' }, 202),
    );
    gateway.on('GET /api/setup/jobs/bm2', () =>
      ok({
        id: 'bm2',
        kind: 'benchmark',
        state: 'failed',
        progress: null,
        result: null,
        error: HTML,
        startedAt: null,
        endedAt: null,
      }),
    );
    gateway.on('POST /api/setup/finish', ok({ reload: 'started' }, 202));
    render();
    await until(() => step() === 'finish', 'the finish step');
    await click('benchmark-start');
    await until(() => q('benchmark-failed') !== null, 'the failure');
    expect(q('benchmark-failed')!.textContent).toContain(HTML);
    await click('finish');
    await until(() => gateway.calls.some((c) => c.path === '/api/setup/finish'), 'the finish');
  });

  it('shows no error after the computer test is cancelled and offers it again (#378)', async () => {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' } }));
    let cancelled = false;
    const job = () => ({
      id: 'bm3',
      kind: 'benchmark',
      state: cancelled ? 'cancelled' : 'running',
      progress: null,
      result: null,
      error: cancelled ? 'cancelled' : null,
      startedAt: null,
      endedAt: null,
    });
    gateway.on('POST /api/setup/benchmark', () =>
      ok({ id: 'bm3', kind: 'benchmark', state: 'running' }, 202),
    );
    gateway.on('GET /api/setup/jobs/bm3', () => ok(job()));
    gateway.on('POST /api/setup/jobs/bm3/cancel', () => {
      cancelled = true;
      return ok(job());
    });
    render();
    await until(() => step() === 'finish', 'the finish step');
    await click('benchmark-start');
    await click('job-cancel');
    await until(
      () => q('job-benchmark')?.getAttribute('data-state') === 'cancelled',
      'the cancelled job',
    );
    // The loop sets an error, if any, right after the last poll.
    await sleep(20);
    fixture!.detectChanges();
    expect(q('benchmark-failed')).toBeNull();
    expect(q('job-cancel')).toBeNull();
    expect(q<HTMLButtonElement>('benchmark-start')!.disabled).toBe(false);
    expect(q<HTMLButtonElement>('finish')!.disabled).toBe(false);
  });

  it('offers no Start menu shortcut outside a Windows bundle', async () => {
    gateway.status(ready({ folder: { state: 'set', path: '/docs' } }));
    render();
    await until(() => step() === 'finish', 'the finish step');
    expect(q('start-menu-shortcut')).toBeNull();
  });

  it('shows run-all reason when indexing is not ready', async () => {
    gateway.status(running());
    gateway.on('POST /api/setup/index', {
      status: 409,
      body: { statusCode: 409, code: 'not_ready', message: 'no service with an index block runs' },
    });
    render();
    await until(() => step() === 'finished', 'the finished view');

    await click('index');
    await until(() => q('action-error') !== null, 'the refusal');

    expect(q('action-error')!.textContent).toContain('Polder AI cannot do this yet.');
    expect(q('action-error-message')!.textContent).toBe('no service with an index block runs');
  });

  it('offers indexing again after a restart when no index run ever started', async () => {
    gateway.status(running({ indexStarted: false, services: READY_SERVICES }));
    let refuse = true;
    gateway.on('POST /api/setup/index', () =>
      refuse
        ? {
            status: 409,
            body: {
              statusCode: 409,
              code: 'not_ready',
              message: 'filesystem-agent: filesystem-agent is not running',
            },
          }
        : ok({ index: 'started' }, 202),
    );
    render();
    await until(() => step() === 'index', 'the index step');
    expect(q('finished')).toBeNull();
    // The admin can still leave for the chat without indexing.
    expect(q<HTMLAnchorElement>('index-skip')!.getAttribute('href')).toBe('/');

    // A refusal keeps the step and shows why.
    await click('index');
    await until(() => q('action-error') !== null, 'the refusal');
    expect(q('action-error-message')!.textContent).toBe(
      'filesystem-agent: filesystem-agent is not running',
    );
    await sleep(STATUS_MS * 2);
    fixture!.detectChanges();
    expect(step()).toBe('index');

    refuse = false;
    await click('index');
    await until(() => step() === 'done', 'the done step');
    expect(q('done')!.textContent).toContain('You started indexing.');
  });

  it('says when indexing already runs', async () => {
    gateway.status(running());
    gateway.on('POST /api/setup/index', ok({ index: 'already-running' }, 200));
    render();
    await until(() => step() === 'finished', 'the finished view');

    await click('index');
    await until(() => q('index-answer') !== null, 'the answer');

    expect(q('index-answer')!.textContent).toContain('Indexing is running already.');
    // That run is the one to show: there is no new run to wait for.
    expect(el().textContent).not.toContain('Starting…');
  });

  /* ---- index status ---------------------------------------------------------------- */

  const INDEX_RUN = {
    id: 'run-1',
    state: 'finished',
    startedAt: '2026-12-07T09:00:00Z',
    endedAt: '2026-12-07T09:05:00Z',
    error: null,
    filesFailed: 0,
  };
  const INDEX_STATUS = {
    agent: 'ok',
    status: {
      phase: null,
      filesDone: null,
      filesTotal: null,
      failed: 0,
      roots: [{ key: 'documents', path: '/srv/example/docs' }],
      lastRun: INDEX_RUN,
    },
  };

  it('shows the index status with the folder, and waits for the run it starts', async () => {
    gateway.status(running());
    gateway.on('GET /api/index/status', ok(INDEX_STATUS));
    gateway.on('POST /api/setup/index', ok({ index: 'started' }, 202));
    render();
    await until(() => step() === 'finished', 'the finished view');
    await until(() => q('index-roots') !== null, 'the index status');
    expect(q('index-roots')!.textContent).toContain('/srv/example/docs');
    expect(q('index-state')!.textContent).toContain('Finished at');

    await click('index');
    await until(() => q('index-answer') !== null, 'the answer');
    // The last run is read once more just before the request (after the status component's
    // own first read), so it is not mistaken for the new one.
    const order = gateway.calls.map((c) => `${c.method} ${c.path}`);
    const reads = order.slice(0, order.indexOf('POST /api/setup/index'));
    expect(reads.filter((c) => c === 'GET /api/index/status').length).toBeGreaterThanOrEqual(2);
    await until(() => q('index-state')!.textContent!.includes('Starting…'), 'the wait');
  });

  it('starts indexing also when the last run cannot be read', async () => {
    gateway.status(running({ indexStarted: false, services: READY_SERVICES }));
    gateway.on('GET /api/index/status', { status: 403, body: { statusCode: 403 } });
    gateway.on('POST /api/setup/index', ok({ index: 'started' }, 202));
    render();
    await until(() => step() === 'index', 'the index step');

    await click('index');
    await until(() => step() === 'done', 'the done step');
    expect(q('done')!.textContent).toContain('You started indexing.');
    expect(gateway.count('POST /api/setup/index')).toBe(1);
  });

  /* ---- resume and polling ---------------------------------------------------------- */

  it('resumes a running download after a reload of the page', async () => {
    localStorage.setItem(SETUP_JOB_STORAGE_KEY, 'dl-5');
    gateway.status(status());
    gateway.on(
      'GET /api/setup/jobs/dl-5',
      ok(job({ id: 'dl-5', kind: 'download-models', progress: progress() })),
    );
    render();

    await until(() => step() === 'models' && q('job-file') !== null, 'the resumed job');

    expect(gateway.count('POST /api/setup/hardware')).toBe(0);
    expect(q('download')).toBeNull();
    expect(q('job-cancel')).not.toBeNull();
  });

  it('forgets a job run-all no longer knows and goes on from the status', async () => {
    localStorage.setItem(SETUP_JOB_STORAGE_KEY, 'gone-1');
    gateway.status(ready());
    gateway.on('GET /api/setup/jobs/gone-1', {
      status: 404,
      body: { statusCode: 404, code: 'job_not_found', message: 'No such setup job' },
    });
    gateway.on('GET /api/settings', { status: 503, body: {} });
    render();

    await until(() => step() === 'branding', 'the branding step');
    await until(() => localStorage.getItem(SETUP_JOB_STORAGE_KEY) === null, 'the forgotten id');
  });

  it('polls the status while setup runs and stops when the page goes', async () => {
    gateway.status(status({ channel: { available: false, mode: null }, state: null }));
    render();
    await until(() => gateway.count('GET /api/setup/status') >= 3, 'three polls');

    fixture!.destroy();
    const polls = gateway.calls.length;
    await sleep(STATUS_MS * 4);

    expect(gateway.calls.length).toBe(polls);
    fixture = null;
  });

  it('stops polling the status once setup was done before', async () => {
    gateway.status(running());
    render();
    await until(() => step() === 'finished', 'the finished view');
    const polls = gateway.count('GET /api/setup/status');
    await sleep(STATUS_MS * 4);

    expect(gateway.count('GET /api/setup/status')).toBe(polls);
  });

  /* ---- refusals while polling ------------------------------------------------------ */

  it('says how to sign in again when the admin session ended, and stops polling', async () => {
    gateway.on('GET /api/setup/status', {
      status: 403,
      body: { statusCode: 403, code: 'admin_required', message: 'Forbidden' },
    });
    render();

    await until(() => step() === 'session-ended', 'the session-ended view');
    const polls = gateway.count('GET /api/setup/status');
    await sleep(STATUS_MS * 4);

    expect(gateway.count('GET /api/setup/status')).toBe(polls);
    expect(q('session-ended')!.textContent).toContain('no longer signed in as the administrator');
    expect(el().textContent).toContain('Polder.cmd');
  });

  it('stops following a job on a 401 and keeps its id for after a new sign-in', async () => {
    localStorage.setItem(SETUP_JOB_STORAGE_KEY, 'dl-3');
    gateway.status(status());
    gateway.on('GET /api/setup/jobs/dl-3', { status: 401, body: { statusCode: 401 } });
    render();

    await until(() => step() === 'session-ended', 'the session-ended view');
    const polls = gateway.calls.length;
    await sleep(STATUS_MS * 4);

    expect(gateway.calls.length).toBe(polls);
    expect(gateway.count('GET /api/setup/jobs/dl-3')).toBe(1);
    expect(localStorage.getItem(SETUP_JOB_STORAGE_KEY)).toBe('dl-3');
  });

  it('ends the session view on a 403 to an action too', async () => {
    gateway.status(status());
    await throughHardware();
    gateway.on('POST /api/setup/models/download', {
      status: 403,
      body: { statusCode: 403, code: 'admin_required', message: 'Forbidden' },
    });

    await click('download');
    await click('download-confirm');
    await until(() => step() === 'session-ended', 'the session-ended view');

    expect(q('action-error')).toBeNull();
  });

  it('stops polling the status on a refused request and offers to try again', async () => {
    let refuse = false;
    gateway.on('GET /api/setup/status', () =>
      refuse
        ? { status: 400, body: { statusCode: 400, code: 'invalid', message: 'bad' } }
        : ok(status({ channel: { available: false, mode: null }, state: null })),
    );
    render();
    await until(() => step() === 'no-channel', 'the first status');
    refuse = true;
    await until(() => q('poll-stopped') !== null, 'the stopped banner');
    const polls = gateway.count('GET /api/setup/status');
    await sleep(STATUS_MS * 4);
    expect(gateway.count('GET /api/setup/status')).toBe(polls);

    refuse = false;
    await click('poll-retry');
    await until(() => q('poll-stopped') === null, 'polling again');
    await until(() => gateway.count('GET /api/setup/status') >= polls + 2, 'two more polls');
  });

  it('asks a failing gateway less and less often', async () => {
    gateway.on('GET /api/setup/status', {
      status: 503,
      body: { statusCode: 503, message: 'Service Unavailable' },
    });
    render();

    await until(() => step() === 'unreachable', 'the unreachable view');
    await sleep(STATUS_MS * 10);

    // At the usual pace this would be about ten requests; doubling waits make it four at most.
    expect(gateway.count('GET /api/setup/status')).toBeLessThanOrEqual(4);
  });

  it('asks a throttling gateway for the job less often too', async () => {
    localStorage.setItem(SETUP_JOB_STORAGE_KEY, 'dl-4');
    gateway.status(status());
    gateway.on('GET /api/setup/jobs/dl-4', {
      status: 429,
      body: { statusCode: 429, code: 'rate_limited', message: 'Too Many Requests' },
    });
    render();

    await sleep(JOB_MS * 16);

    expect(gateway.count('GET /api/setup/jobs/dl-4')).toBeLessThanOrEqual(4);
    expect(localStorage.getItem(SETUP_JOB_STORAGE_KEY)).toBe('dl-4');
  });

  /* ---- accessibility --------------------------------------------------------------- */

  it('gives every control an accessible name', async () => {
    gateway.status(status());
    await throughHardware();
    await click('download');

    const unnamed = [...el().querySelectorAll<HTMLElement>('button, a[href], input, select')]
      .filter((node) => {
        const label =
          node.getAttribute('aria-label') ??
          (node.id ? el().querySelector(`label[for="${node.id}"]`)?.textContent : null) ??
          node.closest('label')?.textContent ??
          node.textContent;
        return !label?.trim();
      })
      .map((node) => node.outerHTML.slice(0, 80));
    expect(unnamed).toEqual([]);
  });
});
