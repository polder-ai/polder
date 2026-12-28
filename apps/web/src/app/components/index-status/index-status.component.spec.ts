/**
 * Behaviour spec for `IndexStatusComponent`: the sentence per state (running per phase with the
 * file counter, embed without one, finished, failed with its reason, interrupted, the agent
 * unavailable or answering oddly, a 403), the folders as `<code>`, the wait for a new run
 * ("Starting…", then the new run, or the calm message after 60 s), and the polling: one fetch on
 * init, every 2 s while a run runs, never two requests at once, paused while the tab is hidden,
 * stopped when nothing runs and when the component goes. The aria-live region holds the
 * sentence and not the counter.
 *
 * The status service is a stub with a controllable answer and latency; timers are fake, so
 * nothing waits and nothing leaves the test.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type {
  IndexPhase,
  IndexRun,
  IndexRunState,
  IndexStatus,
  IndexStatusResponse,
} from '@polder-ai/shared-types';

import { i18nText } from '../../i18n/i18n-text';
import { IndexStatusError, IndexStatusService } from '../../services/index-status.service';
import { formatDateTime } from '../../pages/setup/setup.state';
import { IndexStatusComponent } from './index-status.component';

const ROOTS = [
  { key: 'documents', path: '/srv/example/docs' },
  { key: 'archive', path: '/srv/example/archive' },
];

function run(state: IndexRunState, over: Partial<IndexRun> = {}): IndexRun {
  return {
    id: 'run-1',
    state,
    startedAt: '2026-12-07T09:00:00Z',
    endedAt: state === 'running' ? null : '2026-12-07T09:05:00Z',
    error: null,
    filesFailed: 0,
    ...over,
  };
}

function ok(over: Partial<IndexStatus> = {}): IndexStatusResponse {
  return {
    agent: 'ok',
    status: {
      phase: null,
      filesDone: null,
      filesTotal: null,
      failed: 0,
      roots: ROOTS,
      lastRun: run('finished'),
      ...over,
    },
  };
}

function running(
  phase: IndexPhase | null,
  filesDone: number | null,
  filesTotal: number | null,
  over: Partial<IndexStatus> = {},
): IndexStatusResponse {
  return ok({ phase, filesDone, filesTotal, lastRun: run('running'), ...over });
}

type Answer = IndexStatusResponse | Error;

/** The status service: the answer is read when a request starts, and arrives after `latency`. */
class FakeIndexStatus {
  answer: Answer = ok();
  latency = 0;
  calls = 0;
  active = 0;
  maxActive = 0;
  signals: (AbortSignal | undefined)[] = [];

  async status(signal?: AbortSignal): Promise<IndexStatusResponse> {
    this.calls++;
    this.signals.push(signal);
    this.active++;
    this.maxActive = Math.max(this.maxActive, this.active);
    const answer = this.answer;
    if (this.latency > 0) await new Promise<void>((resolve) => setTimeout(resolve, this.latency));
    this.active--;
    if (answer instanceof Error) throw answer;
    return answer;
  }
}

describe('IndexStatusComponent', () => {
  let service: FakeIndexStatus;
  let fixture: ComponentFixture<IndexStatusComponent> | null;
  let hidden: boolean;

  beforeEach(() => {
    vi.useFakeTimers();
    service = new FakeIndexStatus();
    fixture = null;
    hidden = false;
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        { provide: IndexStatusService, useValue: service },
      ],
    });
  });

  afterEach(() => {
    fixture?.destroy();
    Reflect.deleteProperty(document, 'hidden');
    vi.useRealTimers();
  });

  /** Moves the clock, lets the answers settle, and renders. */
  async function advance(ms: number): Promise<void> {
    await vi.advanceTimersByTimeAsync(ms);
    fixture!.detectChanges();
  }

  async function render(after?: string | null): Promise<void> {
    fixture = TestBed.createComponent(IndexStatusComponent);
    if (after !== undefined) fixture.componentRef.setInput('awaitNewRunAfter', after);
    fixture.detectChanges();
    await advance(0);
  }

  function el(): HTMLElement {
    return fixture!.nativeElement as HTMLElement;
  }

  function q(testId: string): HTMLElement | null {
    return el().querySelector<HTMLElement>(`[data-testid="${testId}"]`);
  }

  function sentence(): string {
    return (q('index-state')?.textContent ?? '').replace(/\s+/g, ' ').trim();
  }

  function setVisibility(isHidden: boolean): void {
    hidden = isHidden;
    document.dispatchEvent(new Event('visibilitychange'));
  }

  /* ---- what it shows -------------------------------------------------------------------- */

  it('shows a running phase with the files done of the total and the folders', async () => {
    service.answer = running('parse', 3, 10, { failed: 2 });
    await render();
    expect(sentence()).toBe('Indexing: reading files');
    expect(q('index-files')!.textContent!.trim()).toBe('3 of 10 files');
    const bar = q('index-progress')!;
    expect(bar.tagName).toBe('PROGRESS');
    expect(bar.getAttribute('value')).toBe('3');
    expect(bar.getAttribute('max')).toBe('10');
    expect(q('index-failed-files')!.textContent!.trim()).toBe(
      'Files that could not be processed: 2',
    );
    // An agent that does not say whether it reads scans gets no note.
    expect(q('index-no-ocr')).toBeNull();
    const paths = Array.from(el().querySelectorAll('[data-testid="index-roots"] li code')).map(
      (c) => c.textContent,
    );
    expect(paths).toEqual(['/srv/example/docs', '/srv/example/archive']);
  });

  it('says that scans are not read only when the agent says so (#486)', async () => {
    service.answer = ok({ ocrAvailable: true, ocrSwitch: 'on' });
    await render();
    expect(q('index-no-ocr')).toBeNull();
  });

  it.each([
    ['on', 'Scans are not read'],
    ['config_off', 'Scans are not read'],
    ['off', 'You can turn it on under Administration > Settings'],
  ] as const)('explains why scans are not read (switch %s)', async (ocrSwitch, text) => {
    service.answer = ok({ ocrAvailable: false, ocrSwitch });
    await render();
    expect(q('index-no-ocr')!.textContent).toContain(text);
  });

  it('counts the files waiting for the classifier while nothing runs (#401)', async () => {
    service.answer = ok({ filesUnclassified: 4 });
    await render();
    expect(q('index-unclassified-files')!.textContent!.trim()).toBe(
      'Files not yet sorted: 4. The next indexing run sorts them.',
    );
    fixture!.destroy();

    for (const answer of [
      ok({ filesUnclassified: 0 }),
      ok(),
      running('classify', 1, 5, { filesUnclassified: 4 }),
    ]) {
      service.answer = answer;
      await render();
      expect(q('index-unclassified-files')).toBeNull();
      fixture!.destroy();
    }
  });

  it('hands every answer, and a failed request as null, to the page around it (#402)', async () => {
    const seen: (IndexStatusResponse | null)[] = [];
    service.answer = ok({ filesToRetry: 3 });
    fixture = TestBed.createComponent(IndexStatusComponent);
    fixture.componentInstance.statusChange.subscribe((r) => seen.push(r));
    fixture.componentRef.setInput('watch', true);
    fixture.detectChanges();
    await advance(0);
    expect(seen).toEqual([ok({ filesToRetry: 3 })]);

    service.answer = new IndexStatusError(0, i18nText('errors.network'));
    await advance(10_000);
    expect(seen[1]).toBeNull();
  });

  it('names every phase', async () => {
    const texts: [IndexPhase, string][] = [
      ['scan', 'Indexing: looking for files'],
      ['parse', 'Indexing: reading files'],
      ['classify', 'Indexing: sorting documents'],
      ['embed', 'Indexing: building the search index'],
    ];
    for (const [phase, text] of texts) {
      service.answer = running(phase, null, null);
      await render();
      expect(sentence()).toBe(text);
      fixture!.destroy();
    }
  });

  it('shows the embed phase with an indeterminate bar and no file counter', async () => {
    service.answer = running('embed', null, null);
    await render();
    expect(sentence()).toBe('Indexing: building the search index');
    const bar = q('index-progress')!;
    expect(bar.hasAttribute('value')).toBe(false);
    expect(q('index-files')).toBeNull();
  });

  it('shows an indeterminate bar with the count when the total is not known', async () => {
    service.answer = running('scan', 120, null);
    await render();
    expect(q('index-progress')!.hasAttribute('value')).toBe(false);
    expect(q('index-files')!.textContent!.trim()).toBe('120 files');
  });

  it('shows when a run finished, in the active language, and stops polling', async () => {
    service.answer = ok();
    await render();
    expect(sentence()).toBe(`Finished at ${formatDateTime('2026-12-07T09:05:00Z', 'en')}`);
    expect(q('index-progress')).toBeNull();
    expect(q('index-failed-files')).toBeNull();
    await advance(20_000);
    expect(service.calls).toBe(1);
  });

  it('with watch, checks every 10 s while nothing runs and follows a run that starts', async () => {
    service.answer = ok();
    fixture = TestBed.createComponent(IndexStatusComponent);
    fixture.componentRef.setInput('watch', true);
    fixture.detectChanges();
    await advance(0);
    expect(service.calls).toBe(1);
    await advance(9_999);
    expect(service.calls).toBe(1);
    await advance(1);
    expect(service.calls).toBe(2);
    service.answer = running('parse', 1, 4);
    await advance(10_000);
    expect(service.calls).toBe(3);
    expect(sentence()).toBe('Indexing: reading files');
    await advance(2_000);
    expect(service.calls).toBe(4);
  });

  it('shows a failed run with its reason as plain text', async () => {
    const reason = '<img src="x" onerror="alert(1)"><b>disk full</b>';
    service.answer = ok({ lastRun: run('failed', { error: reason }) });
    await render();
    expect(sentence()).toBe(`Failed: ${reason}`);
    expect(el().querySelector('img, b')).toBeNull();
  });

  it('shows a failed run without a reason', async () => {
    service.answer = ok({ lastRun: run('failed') });
    await render();
    expect(sentence()).toBe('Failed');
  });

  it('shows an interrupted run', async () => {
    service.answer = ok({ lastRun: run('interrupted') });
    await render();
    expect(sentence()).toBe('Interrupted: the indexing process stopped before it finished');
  });

  it('says when nothing has been indexed yet, and still lists the folders', async () => {
    service.answer = ok({ lastRun: null });
    await render();
    expect(sentence()).toBe('Nothing has been indexed yet.');
    expect(el().querySelectorAll('[data-testid="index-roots"] code')).toHaveLength(2);
  });

  it('says when no folder is set up', async () => {
    service.answer = ok({ roots: [] });
    await render();
    expect(q('index-roots')!.textContent).toContain('No folder is set up.');
  });

  it('says the filesystem agent is not reachable', async () => {
    service.answer = { agent: 'unavailable', status: null };
    await render();
    expect(sentence()).toBe('The filesystem agent is not reachable.');
    expect(q('index-roots')).toBeNull();
    await advance(10_000);
    expect(service.calls).toBe(1);
  });

  it('says the filesystem agent gave an unexpected answer', async () => {
    service.answer = { agent: 'error', status: null };
    await render();
    expect(sentence()).toBe('The filesystem agent gave an unexpected answer.');
  });

  it('shows a short note for a non-admin (403) and does not poll', async () => {
    service.answer = new IndexStatusError(403, i18nText('errors.api.forbidden'));
    await render();
    expect(q('index-forbidden')!.textContent!.trim()).toBe(
      'Only administrators can see the indexing status.',
    );
    expect(q('index-state')).toBeNull();
    await advance(10_000);
    expect(service.calls).toBe(1);
  });

  it('says when the status cannot be loaded, and stops when no run was running', async () => {
    service.answer = new IndexStatusError(502, i18nText('errors.server'));
    await render();
    expect(sentence()).toBe('The indexing status could not be loaded.');
    await advance(10_000);
    expect(service.calls).toBe(1);
  });

  it('goes on polling after a failed request while a run was running', async () => {
    service.answer = running('parse', 1, 10);
    await render();
    service.answer = new IndexStatusError(0, i18nText('errors.network'));
    await advance(2000);
    expect(sentence()).toBe('The indexing status could not be loaded.');
    service.answer = ok();
    await advance(2000);
    expect(sentence()).toContain('Finished at');
    expect(service.calls).toBe(3);
  });

  /* ---- waiting for a new run ------------------------------------------------------------ */

  it('says "Starting…" while the latest run is still the one seen before, then follows the new run', async () => {
    service.answer = ok({ lastRun: run('finished', { id: 'run-1' }) });
    await render('run-1');
    expect(sentence()).toBe('Starting…');
    await advance(2000);
    expect(sentence()).toBe('Starting…');
    expect(service.calls).toBe(2);

    service.answer = running('scan', 0, null, { lastRun: run('running', { id: 'run-2' }) });
    await advance(2000);
    expect(sentence()).toBe('Indexing: looking for files');
    expect(service.calls).toBe(3);

    // It runs, so it goes on, and it stops when that run is over.
    service.answer = ok({ lastRun: run('finished', { id: 'run-2' }) });
    await advance(2000);
    expect(sentence()).toContain('Finished at');
    await advance(10_000);
    expect(service.calls).toBe(4);
  });

  it('waits for a first run when there was none before (null)', async () => {
    service.answer = ok({ lastRun: null });
    await render(null);
    expect(sentence()).toBe('Starting…');
    service.answer = running('scan', 0, null, { lastRun: run('running', { id: 'run-1' }) });
    await advance(2000);
    expect(sentence()).toBe('Indexing: looking for files');
  });

  it('shows "Starting…" before the first answer is in', async () => {
    service.answer = ok({ lastRun: run('finished', { id: 'run-1' }) });
    service.latency = 500;
    await render('run-1');
    expect(sentence()).toBe('Starting…');
  });

  it('gives up after 60 s without a new run with a calm message, and stops', async () => {
    service.answer = ok({ lastRun: run('finished', { id: 'run-1' }) });
    await render('run-1');
    await advance(50_000);
    expect(sentence()).toBe('Starting…');
    await advance(10_000);
    expect(sentence()).toBe(
      'Indexing did not appear to start. Check “polder status” and “polder logs”, then try again.',
    );
    expect(q('index-state')!.getAttribute('role')).toBe('status');
    const calls = service.calls;
    await advance(20_000);
    expect(service.calls).toBe(calls);
  });

  it('keeps waiting while the agent cannot be reached, and gives up in the end', async () => {
    service.answer = { agent: 'unavailable', status: null };
    await render('run-1');
    expect(sentence()).toBe('The filesystem agent is not reachable.');
    await advance(10_000);
    expect(service.calls).toBeGreaterThan(3);
    await advance(50_000);
    expect(sentence()).toContain('did not appear to start');
  });

  it('starts a new wait when the caller passes a new run to wait after', async () => {
    service.answer = ok({ lastRun: run('finished', { id: 'run-1' }) });
    await render();
    expect(sentence()).toContain('Finished at');
    expect(service.calls).toBe(1);

    fixture!.componentRef.setInput('awaitNewRunAfter', 'run-1');
    fixture!.detectChanges();
    await advance(0);
    expect(service.calls).toBe(2);
    expect(sentence()).toBe('Starting…');
    await advance(2000);
    expect(service.calls).toBe(3);
  });

  /* ---- polling -------------------------------------------------------------------------- */

  it('fetches once on init, then every 2 s while a run is running', async () => {
    service.answer = running('parse', 1, 10);
    await render();
    expect(service.calls).toBe(1);
    await advance(1999);
    expect(service.calls).toBe(1);
    await advance(1);
    expect(service.calls).toBe(2);
    await advance(4000);
    expect(service.calls).toBe(4);
  });

  it('follows the counter and stops when the run finishes', async () => {
    service.answer = running('parse', 1, 10);
    await render();
    service.answer = running('parse', 7, 10);
    await advance(2000);
    expect(q('index-files')!.textContent!.trim()).toBe('7 of 10 files');
    service.answer = ok();
    await advance(2000);
    expect(sentence()).toContain('Finished at');
    expect(q('index-files')).toBeNull();
    const calls = service.calls;
    await advance(30_000);
    expect(service.calls).toBe(calls);
  });

  it('never has two requests under way, also when answers are slower than the interval', async () => {
    service.answer = running('parse', 1, 10);
    service.latency = 5000;
    await render();
    await advance(30_000);
    expect(service.maxActive).toBe(1);
    // Each request starts 2 s after the previous one was answered: 7 s apart.
    expect(service.calls).toBe(5);
  });

  it('pauses while the tab is hidden and fetches again when it is visible', async () => {
    service.answer = running('parse', 1, 10);
    await render();
    setVisibility(true);
    await advance(20_000);
    expect(service.calls).toBe(1);

    setVisibility(false);
    await advance(0);
    expect(service.calls).toBe(2);
    await advance(2000);
    expect(service.calls).toBe(3);
  });

  it('does not schedule the next fetch when the answer arrives in a hidden tab', async () => {
    service.answer = running('parse', 1, 10);
    service.latency = 1000;
    await render();
    setVisibility(true);
    await advance(10_000);
    expect(service.calls).toBe(1);
    setVisibility(false);
    await advance(0);
    expect(service.calls).toBe(2);
  });

  it('does not fetch again on a visible tab when nothing runs', async () => {
    service.answer = ok();
    await render();
    setVisibility(true);
    setVisibility(false);
    await advance(10_000);
    expect(service.calls).toBe(1);
  });

  it('still fetches once on init in a hidden tab', async () => {
    hidden = true;
    service.answer = running('parse', 1, 10);
    await render();
    expect(service.calls).toBe(1);
    await advance(10_000);
    expect(service.calls).toBe(1);
  });

  it('stops polling and aborts a request under way when it is destroyed', async () => {
    service.answer = running('parse', 1, 10);
    service.latency = 1000;
    await render();
    await advance(1000);
    await advance(2000);
    expect(service.calls).toBe(2);
    fixture!.destroy();
    expect(service.signals.at(-1)?.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(service.calls).toBe(2);
    // The listener is gone too: becoming visible again fetches nothing.
    setVisibility(true);
    setVisibility(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(service.calls).toBe(2);
  });

  /* ---- accessibility -------------------------------------------------------------------- */

  it('keeps the sentence in a polite status region and the counter outside it', async () => {
    service.answer = running('parse', 3, 10, { failed: 1 });
    await render();
    const region = el().querySelector<HTMLElement>('[role="status"][aria-live="polite"]')!;
    expect(region).not.toBeNull();
    expect(region.textContent).toContain('Indexing: reading files');
    expect(region.textContent).not.toContain('3 of 10');
    expect(region.contains(q('index-files'))).toBe(false);
    expect(region.contains(q('index-progress'))).toBe(false);
    expect(region.contains(q('index-failed-files'))).toBe(false);
    expect(q('index-progress')!.getAttribute('aria-label')).toBe('Indexing progress');
  });
});
