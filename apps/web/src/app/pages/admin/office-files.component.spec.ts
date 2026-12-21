/**
 * Behaviour spec for `OfficeFilesComponent` ("Older Office files", #239): it asks the gateway
 * for the installed LibreOffice programs and the stored choice on load, lists them with their
 * version, turns LibreOffice on with a found or a typed program and off again, shows the
 * outcome (agent restarted or not, restart failed) and the reason the gateway refuses a path
 * under the field, checks the program's name before it sends anything, and shows a note instead
 * under sign-in (the setup routes answer 404 there). `fetch` is replaced by a fake gateway;
 * nothing leaves the test. Runs zoneless.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { SetupJob } from '@polder-ai/shared-types';

import { CATALOG_FILES } from '../../../testing/i18n-testing';
import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { LanguageService } from '../../i18n/language.service';
import { BrandingService } from '../../services/branding.service';
import { SETUP_POLL_INTERVALS } from '../setup/setup.state';
import { OfficeFilesComponent, hasProgramName, officePathProblem } from './office-files.component';

const PROGRAM = '/opt/libreoffice24.8/program/soffice';
const OTHER = '/usr/lib/libreoffice/program/soffice';

function job(kind: SetupJob['kind'], over: Partial<SetupJob> = {}): SetupJob {
  return {
    id: 'job-1',
    kind,
    state: 'succeeded',
    progress: null,
    result: null,
    error: null,
    startedAt: null,
    endedAt: null,
    ...over,
  };
}

function found(over: Record<string, unknown> = {}): SetupJob {
  return job('find-libreoffice', {
    result: {
      installations: [
        { path: PROGRAM, version: '24.8.2.1', error: null },
        { path: OTHER, version: null, error: 'LibreOffice 7.3 is too old' },
      ],
      current: null,
      ...over,
    } as SetupJob['result'],
  });
}

interface Call {
  method: string;
  path: string;
  body: unknown;
}

async function settle(fixture: ComponentFixture<unknown>): Promise<void> {
  for (let i = 0; i < 6; i++) {
    await new Promise<void>((resolve) => setTimeout(resolve, 5));
    fixture.detectChanges();
  }
}

function q<T extends HTMLElement>(root: HTMLElement, id: string): T {
  return root.querySelector<T>(`[data-testid="${id}"]`) as T;
}

function text(root: HTMLElement, id: string): string {
  return (q(root, id)?.textContent ?? '').replace(/\s+/g, ' ').trim();
}

describe('OfficeFilesComponent', () => {
  let originalFetch: typeof fetch;
  let calls: Call[];
  /** Answers per `METHOD path`; a function gets the call. */
  let routes: Map<string, (call: Call) => { status: number; body: unknown }>;

  beforeEach(() => {
    calls = [];
    routes = new Map();
    originalFetch = globalThis.fetch;
    globalThis.fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
      const url = new URL(String(input));
      const call: Call = {
        method: init.method ?? 'GET',
        path: url.pathname,
        body: typeof init.body === 'string' ? JSON.parse(init.body) : undefined,
      };
      calls.push(call);
      const route = routes.get(`${call.method} ${call.path}`);
      const answer = route
        ? route(call)
        : { status: 500, body: { statusCode: 500, message: 'no route' } };
      return new Response(JSON.stringify(answer.body), {
        status: answer.status,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
  });
  afterEach(() => {
    globalThis.fetch = originalFetch;
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  /** A job that is already finished when it is first read. */
  function jobRoute(path: string, kind: SetupJob['kind'], answer: SetupJob): void {
    routes.set(`POST ${path}`, () => ({
      status: 202,
      body: { id: 'job-1', kind, state: 'running' },
    }));
    routes.set(`GET /api/setup/jobs/job-1`, () => ({ status: 200, body: answer }));
  }

  async function setup(initial: SetupJob = found(), lang: 'en' | 'nl' = 'en') {
    jobRoute('/api/setup/libreoffice/find', 'find-libreoffice', initial);
    const productName = signal('Polder AI');
    TestBed.configureTestingModule({
      imports: [OfficeFilesComponent],
      providers: [
        provideZonelessChangeDetection(),
        { provide: SETUP_POLL_INTERVALS, useValue: { status: 5, job: 5 } },
        { provide: BrandingService, useValue: { name: productName } },
      ],
    });
    if (lang !== 'en') TestBed.inject(LanguageService).set(lang);
    const fixture = TestBed.createComponent(OfficeFilesComponent);
    fixture.detectChanges();
    await settle(fixture);
    return { fixture, el: fixture.nativeElement as HTMLElement, productName };
  }

  const posts = (): Call[] => calls.filter((c) => c.method === 'POST');

  it('searches on load and lists the installations with their version or why they cannot be used', async () => {
    const { el } = await setup();

    expect(posts().map((c) => c.path)).toEqual(['/api/setup/libreoffice/find']);
    expect(text(el, 'office-state')).toContain('Off.');
    const items = Array.from(el.querySelectorAll('[data-testid="office-found-item"]'));
    expect(items).toHaveLength(2);
    expect(items[0]!.textContent).toContain(PROGRAM);
    expect(items[0]!.textContent).toContain('Version 24.8.2.1');
    expect(items[1]!.textContent).toContain('Cannot be used');
    expect(items[1]!.textContent).toContain('LibreOffice 7.3 is too old');
    // Only a usable installation can be turned on.
    expect(el.querySelectorAll('[data-testid="office-use"]')).toHaveLength(1);
    expect(q(el, 'office-off')).toBeNull();
    expect(text(el, 'office')).toContain('never ships or downloads LibreOffice');
  });

  it('shows what is on, with its version and program, and offers to turn it off', async () => {
    const { el } = await setup(
      found({ current: { enabled: true, path: PROGRAM, version: '24.8.2.1' } }),
    );

    expect(text(el, 'office-state')).toContain('On.');
    expect(text(el, 'office-state')).toContain('LibreOffice 24.8.2.1');
    expect(text(el, 'office-current-path')).toBe(PROGRAM);
    expect(q(el, 'office-off')).not.toBeNull();
  });

  it('explains why LibreOffice could be worth switching on', async () => {
    const { el } = await setup();
    const why = text(el, 'office-why');
    expect(why).toContain('Why would I use LibreOffice?');
    expect(why).toContain('Headers, footers, footnotes');
    expect(why).toContain('you do not need it');
  });

  it('says when nothing is found, and shows a damaged setting as plain text', async () => {
    const { el } = await setup(
      found({ installations: [], problem: 'the choice file <b>is</b> damaged' }),
    );

    expect(text(el, 'office-none')).toContain('No LibreOffice found');
    expect(text(el, 'office-problem')).toContain('the choice file <b>is</b> damaged');
    expect(el.querySelector('[data-testid="office-problem"] b')).toBeNull();
  });

  it('says a damaged setting in Dutch from its code, and keeps the English for an unknown one (#261)', async () => {
    const dutch = await setup(
      found({
        installations: [],
        problem: 'libreoffice.json is not a valid LibreOffice choice (unknown layout)',
        problem_code: 'libreoffice_choice_damaged',
        problem_params: { path: '/data/libreoffice.json' },
      }),
      'nl',
    );
    expect(text(dutch.el, 'office-problem')).toContain(
      'De LibreOffice-instelling /data/libreoffice.json is beschadigd: er staat geen geldige keuze in.',
    );
    expect(text(dutch.el, 'office-problem')).not.toContain('unknown layout');
  });

  it('keeps the English text of a problem with a code this page does not know (#261)', async () => {
    TestBed.resetTestingModule();
    const { el } = await setup(
      found({
        installations: [],
        problem: 'something newer',
        problem_code: 'from_a_newer_server',
        problem_params: {},
      }),
      'nl',
    );
    expect(text(el, 'office-problem')).toContain('something newer');
  });

  it('turns on with a found installation, then shows the outcome and the new state', async () => {
    const { fixture, el } = await setup();
    jobRoute(
      '/api/setup/libreoffice',
      'libreoffice',
      job('libreoffice', {
        result: {
          enabled: true,
          path: PROGRAM,
          version: '24.8.2.1',
          restarted: ['filesystem-agent'],
        },
      }),
    );

    q<HTMLButtonElement>(el, 'office-use').click();
    await settle(fixture);

    expect(posts().at(-1)).toEqual({
      method: 'POST',
      path: '/api/setup/libreoffice',
      body: { enabled: true, path: PROGRAM },
    });
    expect(text(el, 'office-outcome')).toContain('The documents agent restarted');
    expect(text(el, 'office-state')).toContain('On.');
    expect(text(el, 'office-current-path')).toBe(PROGRAM);
  });

  it('turns on with a typed path (quotes of a pasted path removed) and clears the field', async () => {
    const { fixture, el } = await setup();
    jobRoute(
      '/api/setup/libreoffice',
      'libreoffice',
      job('libreoffice', { result: { enabled: true, path: PROGRAM, version: '24.8.2.1' } }),
    );
    const input = q<HTMLInputElement>(el, 'office-path');
    input.value = `"${PROGRAM}"`;
    input.dispatchEvent(new Event('input'));
    fixture.detectChanges();
    q<HTMLButtonElement>(el, 'office-on').click();
    await settle(fixture);

    expect(posts().at(-1)?.body).toEqual({ enabled: true, path: PROGRAM });
    // The gateway did not say whether the agent restarted (an older run-all): say when it applies.
    expect(text(el, 'office-outcome')).toContain('reads the setting when it next starts');
    expect(q<HTMLInputElement>(el, 'office-path').value).toBe('');
  });

  it('sends nothing for a path that is not named as the program, or is empty', async () => {
    const { fixture, el } = await setup();
    const input = q<HTMLInputElement>(el, 'office-path');

    q<HTMLButtonElement>(el, 'office-on').click();
    await settle(fixture);
    expect(text(el, 'office-path-error')).toContain('Type the full path');

    input.value = '/bin/sh';
    input.dispatchEvent(new Event('input'));
    q<HTMLButtonElement>(el, 'office-on').click();
    await settle(fixture);
    expect(text(el, 'office-path-error')).toContain('must be named soffice');
    expect(posts()).toHaveLength(1); // only the search on load
  });

  it("shows the gateway's reason for a refused path under the field", async () => {
    const { fixture, el } = await setup();
    routes.set('POST /api/setup/libreoffice', () => ({
      status: 400,
      body: {
        statusCode: 400,
        code: 'invalid',
        message: 'Invalid setup request: path',
        fieldErrors: { path: 'must be an absolute path' },
      },
    }));
    const input = q<HTMLInputElement>(el, 'office-path');
    input.value = 'program/soffice';
    input.dispatchEvent(new Event('input'));
    q<HTMLButtonElement>(el, 'office-on').click();
    await settle(fixture);

    expect(text(el, 'office-path-error')).toContain('Type the full path, starting with');
    expect(q(el, 'office-error')).toBeNull();
  });

  it('shows why a job that checked the program failed, and keeps the old state', async () => {
    const { fixture, el } = await setup(
      found({ current: { enabled: true, path: PROGRAM, version: '24.8.2.1' } }),
    );
    jobRoute(
      '/api/setup/libreoffice',
      'libreoffice',
      job('libreoffice', {
        state: 'failed',
        progress: { step: 'libreoffice', step_index: 1, steps: 2 } as SetupJob['progress'],
        error: 'the file is writable by other users',
      }),
    );
    const input = q<HTMLInputElement>(el, 'office-path');
    input.value = OTHER;
    input.dispatchEvent(new Event('input'));
    q<HTMLButtonElement>(el, 'office-on').click();
    await settle(fixture);

    expect(text(el, 'job-error-text')).toBe('the file is writable by other users');
    expect(q(el, 'office-outcome')).toBeNull();
    expect(text(el, 'office-state')).toContain('On.');
  });

  it('turns off, and says so when the agent did not restart because the restart failed', async () => {
    const { fixture, el } = await setup(
      found({ current: { enabled: true, path: PROGRAM, version: '24.8.2.1' } }),
    );
    // The failed restart: the choice is saved; the follow-up search reads it back.
    routes.set('POST /api/setup/libreoffice', () => ({
      status: 202,
      body: { id: 'job-2', kind: 'libreoffice', state: 'running' },
    }));
    routes.set('GET /api/setup/jobs/job-2', () => ({
      status: 200,
      body: job('libreoffice', {
        id: 'job-2',
        state: 'failed',
        progress: { step: 'restart', step_index: 2, steps: 2 } as SetupJob['progress'],
        error: 'The LibreOffice setting is saved, but the documents agent did not restart',
      }),
    }));
    routes.set('POST /api/setup/libreoffice/find', () => ({
      status: 202,
      body: { id: 'job-3', kind: 'find-libreoffice', state: 'running' },
    }));
    routes.set('GET /api/setup/jobs/job-3', () => ({
      status: 200,
      body: { ...found({ current: { enabled: false, path: '', version: '' } }), id: 'job-3' },
    }));

    q<HTMLButtonElement>(el, 'office-off').click();
    await settle(fixture);

    expect(posts().map((c) => c.body)).toContainEqual({ enabled: false });
    expect(text(el, 'office-outcome')).toContain(
      'The setting is saved, but the documents agent did not restart',
    );
    expect(text(el, 'office-outcome-server')).toContain('saved');
    expect(text(el, 'office-state')).toContain('Off.');
  });

  it('shows a note instead of the controls under sign-in (the routes answer 404)', async () => {
    routes.set('POST /api/setup/libreoffice/find', () => ({
      status: 404,
      body: { statusCode: 404, message: 'Not Found' },
    }));
    TestBed.configureTestingModule({
      imports: [OfficeFilesComponent],
      providers: [provideZonelessChangeDetection()],
    });
    const fixture = TestBed.createComponent(OfficeFilesComponent);
    fixture.detectChanges();
    await settle(fixture);
    const el = fixture.nativeElement as HTMLElement;

    expect(text(el, 'office-not-here')).toContain('single-user installations only');
    expect(q(el, 'office-search')).toBeNull();
    expect(q(el, 'office-path')).toBeNull();
  });

  it('does not raise an alert when run-all is busy on load: the setting is just not known', async () => {
    routes.set('POST /api/setup/libreoffice/find', () => ({
      status: 409,
      body: { statusCode: 409, code: 'busy', message: 'another setup job runs' },
    }));
    TestBed.configureTestingModule({
      imports: [OfficeFilesComponent],
      providers: [provideZonelessChangeDetection()],
    });
    const fixture = TestBed.createComponent(OfficeFilesComponent);
    fixture.detectChanges();
    await settle(fixture);
    const el = fixture.nativeElement as HTMLElement;

    expect(q(el, 'office-error')).toBeNull();
    expect(el.querySelector('[role="alert"]')).toBeNull();
    expect(text(el, 'office-state')).toContain('The current setting is not known');
    expect(q<HTMLButtonElement>(el, 'office-search').disabled).toBe(false);

    jobRoute('/api/setup/libreoffice/find', 'find-libreoffice', found());
    q<HTMLButtonElement>(el, 'office-search').click();
    await settle(fixture);
    expect(q(el, 'office-error')).toBeNull();
    expect(text(el, 'office-state')).toContain('Off.');
    expect(el.querySelectorAll('[data-testid="office-found-item"]')).toHaveLength(2);
  });

  it('shows the answer of a busy run-all when the user searches again', async () => {
    const { fixture, el } = await setup();
    routes.set('POST /api/setup/libreoffice/find', () => ({
      status: 409,
      body: { statusCode: 409, code: 'busy', message: 'another setup job runs' },
    }));
    q<HTMLButtonElement>(el, 'office-search').click();
    await settle(fixture);

    expect(text(el, 'office-error')).toContain('busy with another setup step');
    expect(text(el, 'office-error')).toContain('another setup job runs');
  });

  it("leaves run-all's English out of a refusal on a Dutch page (#356)", async () => {
    const refuse = () => ({
      status: 409,
      body: { statusCode: 409, code: 'busy', message: 'another setup job runs' },
    });
    const { fixture, el } = await setup(found(), 'nl');
    routes.set('POST /api/setup/libreoffice/find', refuse);
    q<HTMLButtonElement>(el, 'office-search').click();
    await settle(fixture);

    expect(text(el, 'office-error')).toContain('bezig met een andere installatiestap');
    expect(text(el, 'office-error')).not.toContain('another setup job runs');
  });

  it('still shows the Dutch text of a refusal whose code this page knows (#356)', async () => {
    const { fixture, el } = await setup(found(), 'nl');
    routes.set('POST /api/setup/libreoffice', () => ({
      status: 400,
      body: {
        statusCode: 400,
        code: 'invalid',
        message: 'the LibreOffice program is named soffice',
        reasonCode: 'libreoffice_wrong_name',
        reasonParams: { names: 'soffice', name: 'foo' },
      },
    }));
    q<HTMLButtonElement>(el, 'office-use').click();
    await settle(fixture);

    expect(text(el, 'office-error')).toContain('Het programma moet soffice heten, niet foo.');
    expect(text(el, 'office-error')).not.toContain('is named');
  });

  it('drops the error of an earlier step once the search it belonged to succeeds (#356)', async () => {
    const { fixture, el } = await setup(job('find-libreoffice', { state: 'running' }));
    routes.set('POST /api/setup/jobs/job-1/cancel', () => ({
      status: 502,
      body: { statusCode: 502, code: 'channel_error', message: 'unexpected' },
    }));
    q<HTMLButtonElement>(el, 'job-cancel').click();
    await settle(fixture);
    expect(q(el, 'office-error')).not.toBeNull();

    routes.set('GET /api/setup/jobs/job-1', () => ({ status: 200, body: found() }));
    await settle(fixture);

    expect(q(el, 'office-error')).toBeNull();
    expect(el.querySelectorAll('[data-testid="office-found-item"]')).toHaveLength(2);
  });

  it('says the setting is not known once a search ended without a result', async () => {
    const { el } = await setup(job('find-libreoffice', { state: 'failed', error: 'it broke' }));

    expect(text(el, 'office-state')).toContain('The current setting is not known');
    expect(text(el, 'office-state')).not.toContain('Looking for');
  });

  it('keeps the typed path usable while a search runs, and cancels the search on request', async () => {
    const { fixture, el } = await setup(job('find-libreoffice', { state: 'running' }));
    expect(text(el, 'office-state')).toContain('Looking for the current setting');
    expect(q<HTMLInputElement>(el, 'office-path').disabled).toBe(false);
    expect(q<HTMLButtonElement>(el, 'office-on').disabled).toBe(true);

    routes.set('POST /api/setup/jobs/job-1/cancel', () => ({
      status: 200,
      body: job('find-libreoffice', { state: 'cancelled' }),
    }));
    q<HTMLButtonElement>(el, 'job-cancel').click();
    await settle(fixture);

    expect(calls.map((c) => `${c.method} ${c.path}`)).toContain(
      'POST /api/setup/jobs/job-1/cancel',
    );
    expect(text(el, 'office-error')).toContain('The search was cancelled');
    expect(text(el, 'office-state')).toContain('The current setting is not known');
    expect(q(el, 'job-cancel')).toBeNull();
  });

  it('disables the typed path while a change runs, and offers no cancel for it', async () => {
    const { fixture, el } = await setup();
    routes.set('POST /api/setup/libreoffice', () => ({
      status: 202,
      body: { id: 'job-2', kind: 'libreoffice', state: 'running' },
    }));
    routes.set('GET /api/setup/jobs/job-2', () => ({
      status: 200,
      body: job('libreoffice', { id: 'job-2', state: 'running' }),
    }));
    q<HTMLButtonElement>(el, 'office-use').click();
    await settle(fixture);

    expect(q<HTMLInputElement>(el, 'office-path').disabled).toBe(true);
    expect(q(el, 'job-cancel')).toBeNull();
  });

  it('moves focus to the outcome when a change ends, and to the error when it fails', async () => {
    const { fixture, el } = await setup();
    document.body.appendChild(el);
    jobRoute(
      '/api/setup/libreoffice',
      'libreoffice',
      job('libreoffice', { result: { enabled: true, path: PROGRAM, version: '24.8.2.1' } }),
    );
    q<HTMLButtonElement>(el, 'office-use').click();
    await settle(fixture);
    expect(document.activeElement).toBe(q(el, 'office-outcome'));

    routes.set('POST /api/setup/libreoffice', () => ({
      status: 500,
      body: { statusCode: 500, message: 'broken' },
    }));
    q<HTMLButtonElement>(el, 'office-off').click();
    await settle(fixture);
    expect(q(el, 'office-error')).not.toBeNull();
    expect(document.activeElement).toBe(q(el, 'office-error'));
    el.remove();
  });

  it('links each "use this" button to the path it applies to', async () => {
    const { el } = await setup(
      found({ installations: [{ path: PROGRAM, version: '24.8.2.1', error: null }] }),
    );
    const button = q<HTMLButtonElement>(el, 'office-use');
    const id = button.getAttribute('aria-describedby');
    expect(id).toBeTruthy();
    expect(el.querySelector(`#${id}`)?.textContent).toBe(PROGRAM);
  });

  it('points the typed path at its error while one shows', async () => {
    const { fixture, el } = await setup();
    const input = q<HTMLInputElement>(el, 'office-path');
    expect(input.getAttribute('aria-describedby')).toBe('office-path-hint');

    q<HTMLButtonElement>(el, 'office-on').click();
    await settle(fixture);

    expect(q(el, 'office-path-error').id).toBe('office-path-error');
    expect(input.getAttribute('aria-describedby')).toBe('office-path-hint office-path-error');
    expect(input.getAttribute('aria-invalid')).toBe('true');
  });

  it('shows the reason for a refused found program in the general area, not under the field', async () => {
    const { fixture, el } = await setup();
    routes.set('POST /api/setup/libreoffice', () => ({
      status: 400,
      body: {
        statusCode: 400,
        code: 'invalid',
        message: 'Invalid setup request: path',
        fieldErrors: { path: 'must be an absolute path' },
      },
    }));
    q<HTMLButtonElement>(el, 'office-use').click();
    await settle(fixture);

    expect(q(el, 'office-path-error')).toBeNull();
    expect(q<HTMLInputElement>(el, 'office-path').getAttribute('aria-invalid')).toBeNull();
    expect(text(el, 'office-error')).toContain('Type the full path, starting with');
  });

  it('shows a stored setting that could not be read as such, never as Off', async () => {
    const { el } = await setup(found({ current: null, currentUnreadable: true }));

    expect(text(el, 'office-state')).toContain('The stored setting could not be read');
    expect(text(el, 'office-state')).not.toContain('Off.');
    // The message offers to turn it off, so the button is there.
    expect(q(el, 'office-off')).not.toBeNull();
  });

  const NO_BLOCK = {
    enforced: false,
    method: 'bwrap',
    problem: 'bubblewrap (bwrap) is not installed',
  };

  it("cannot switch on where Polder cannot block LibreOffice's network access", async () => {
    const { el, fixture } = await setup(found({ confinement: NO_BLOCK }));

    expect(text(el, 'office-no-network-block')).toContain(
      "Polder AI cannot block LibreOffice's network access on this computer, so it cannot be switched on. Older Office files are read with the built-in readers.",
    );
    expect(text(el, 'office-no-network-block')).toContain('bubblewrap (bwrap) is not installed');
    expect(q<HTMLButtonElement>(el, 'office-use').disabled).toBe(true);
    expect(q<HTMLButtonElement>(el, 'office-on').disabled).toBe(true);
    expect(q<HTMLInputElement>(el, 'office-path').disabled).toBe(true);
    expect(text(el, 'office-state')).toContain('Off.');

    // Even a submitted form sends nothing.
    q<HTMLInputElement>(el, 'office-path').form!.requestSubmit();
    await settle(fixture);
    expect(posts().map((c) => c.path)).toEqual(['/api/setup/libreoffice/find']);
  });

  it('says a switched-on LibreOffice is not used where its network cannot be blocked', async () => {
    const { el } = await setup(
      found({
        current: { enabled: true, path: PROGRAM, version: '24.8.2.1' },
        confinement: NO_BLOCK,
      }),
    );

    expect(text(el, 'office-not-used')).toContain('currently not used');
    expect(text(el, 'office-state')).not.toContain('On. ');
    expect(q<HTMLButtonElement>(el, 'office-off').disabled).toBe(false);
  });

  it('keeps the switch usable where the network is blocked, or an older gateway does not say', async () => {
    for (const over of [{ confinement: { enforced: true, method: 'sandbox-exec' } }, {}]) {
      TestBed.resetTestingModule();
      const { el } = await setup(found(over));
      expect(q(el, 'office-no-network-block')).toBeNull();
      expect(q<HTMLButtonElement>(el, 'office-use').disabled).toBe(false);
      expect(q<HTMLButtonElement>(el, 'office-on').disabled).toBe(false);
    }
  });

  it('has Dutch texts', async () => {
    const { el } = await setup(found(), 'nl');
    expect(text(el, 'office')).toContain('Oudere Office-bestanden');
    expect(text(el, 'office')).toContain('levert LibreOffice nooit mee');
  });

  it('names the product by its configured name, not "Polder" (#390)', async () => {
    const enabled = { enabled: true, path: PROGRAM, version: '24.8.2.1' };
    for (const [lang, state, intro, hint] of [
      [
        'en',
        'On. Example Assist reads .doc',
        'Example Assist reads older',
        'Example Assist checks it',
      ],
      [
        'nl',
        'Aan. Example Assist leest .doc',
        'Example Assist leest oudere',
        'Example Assist controleert',
      ],
    ] as const) {
      TestBed.resetTestingModule();
      const { el, fixture, productName } = await setup(found({ current: enabled }), lang);
      productName.set('Example Assist');
      fixture.detectChanges();
      await settle(fixture);
      expect(text(el, 'office-state')).toContain(state);
      expect(text(el, 'office')).toContain(intro);
      expect(text(el, 'office')).toContain(hint);
      expect(text(el, 'office')).not.toMatch(/\bPolder\b/);
    }

    TestBed.resetTestingModule();
    const blocked = await setup(found({ confinement: NO_BLOCK, current: enabled }));
    blocked.productName.set('Example Assist');
    blocked.fixture.detectChanges();
    expect(text(blocked.el, 'office-no-network-block')).toContain('Example Assist cannot block');
    expect(text(blocked.el, 'office-not-used')).toContain('until Example Assist can block');
    expect(text(blocked.el, 'office')).not.toMatch(/\bPolder\b/);
  });

  it('says in Dutch why LibreOffice cannot be switched on', async () => {
    const { el } = await setup(found({ confinement: NO_BLOCK }), 'nl');
    expect(text(el, 'office-no-network-block')).toContain(
      'Polder AI kan de netwerktoegang van LibreOffice op deze computer niet blokkeren',
    );
  });

  it('says in Dutch why the block is missing and why a program cannot be used, by their codes (#261)', async () => {
    const { el } = await setup(
      found({
        installations: [
          {
            path: OTHER,
            version: null,
            error:
              "Polder cannot block LibreOffice's network access, so LibreOffice is not started",
            error_code: 'libreoffice_unconfined_not_started',
            error_params: { problem_code: 'windows' },
          },
        ],
        confinement: {
          ...NO_BLOCK,
          method: 'none',
          problem: 'Windows offers no way',
          problem_code: 'windows',
        },
      }),
      'nl',
    );
    expect(text(el, 'office-block-problem')).toBe(
      '(Windows biedt geen manier om een programma zonder netwerk te starten)',
    );
    expect(text(el, 'office-found-error')).toBe(
      'Polder AI kan de netwerktoegang van LibreOffice op deze computer niet blokkeren, dus wordt LibreOffice niet gestart.',
    );
  });

  it('shows the English reason for a program or a block without a code it knows', async () => {
    const { el } = await setup(
      found({ confinement: { ...NO_BLOCK, problem_code: 'newer' } }),
      'nl',
    );
    expect(text(el, 'office-block-problem')).toBe('(bubblewrap (bwrap) is not installed)');
    expect(text(el, 'office-found-error')).toBe('LibreOffice 7.3 is too old');
  });
});

describe('office path checks', () => {
  it('reads the program name from either separator, in any case', () => {
    expect(hasProgramName('/usr/bin/soffice')).toBe(true);
    expect(hasProgramName(String.raw`\lo\program\SOFFICE.EXE`)).toBe(true);
    expect(hasProgramName('/opt/lo/program/soffice.bin')).toBe(true);
    expect(hasProgramName('/bin/sh')).toBe(false);
    expect(hasProgramName('/opt/lo/soffice/')).toBe(false);
  });

  it('turns a problem into a text key, and nothing for a good path', () => {
    expect(officePathProblem(PROGRAM)).toBeNull();
    expect(officePathProblem('')?.key).toBe('setup.path.empty');
    expect(officePathProblem('/bin/sh')?.key).toBe('admin.libreoffice.pathName');
  });

  it('has the same office texts in both catalogs', () => {
    const keys = (lang: 'en' | 'nl') =>
      Object.keys(
        (CATALOG_FILES[lang]['admin'] as Record<string, Record<string, unknown>>)['libreoffice']!,
      );
    expect(keys('nl').sort()).toEqual(keys('en').sort());
  });
});
