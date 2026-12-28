/**
 * Spec for `IndexingPageComponent` (Administration → Indexing): the page title and intro, the
 * index status component, and "Retry failed files" (issue #402): it shows only with files to
 * retry, names how many, is disabled while a run is going, asks the setup API for a retrying
 * run, and shows its answer or refusal. The status service and the setup API are stubs.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { IndexStatusResponse } from '@polder-ai/shared-types';
import { vi } from 'vitest';

import { IndexStatusService } from '../../services/index-status.service';
import { SetupApiError, SetupApiService } from '../setup/setup-api.service';
import { i18nText } from '../../i18n/i18n-text';
import { IndexingPageComponent } from './indexing.component';

function answerWith(
  extra: {
    filesToRetry?: number;
    state?: 'finished' | 'running';
    id?: string;
    ocrAvailable?: boolean;
  } = {},
): IndexStatusResponse {
  const running = extra.state === 'running';
  return {
    agent: 'ok',
    status: {
      phase: running ? 'parse' : null,
      filesDone: running ? 1 : null,
      filesTotal: running ? 10 : null,
      failed: 0,
      roots: [{ key: 'documents', path: '/srv/example/docs' }],
      lastRun: {
        id: extra.id ?? 'run-1',
        state: extra.state ?? 'finished',
        startedAt: '2026-12-07T09:00:00Z',
        endedAt: running ? null : '2026-12-07T09:05:00Z',
        error: null,
        filesFailed: 0,
      },
      ...(extra.filesToRetry === undefined ? {} : { filesToRetry: extra.filesToRetry }),
      ...(extra.ocrAvailable === undefined ? {} : { ocrAvailable: extra.ocrAvailable }),
    },
  };
}

describe('IndexingPageComponent', () => {
  let fixture: ComponentFixture<IndexingPageComponent>;
  let index: ReturnType<typeof vi.fn>;

  async function open(answer: IndexStatusResponse): Promise<void> {
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        { provide: IndexStatusService, useValue: { status: () => Promise.resolve(answer) } },
        { provide: SetupApiService, useValue: { index } },
      ],
    });
    fixture = TestBed.createComponent(IndexingPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();
  }

  const el = (): HTMLElement => fixture.nativeElement as HTMLElement;
  const button = (): HTMLButtonElement | null =>
    el().querySelector<HTMLButtonElement>('[data-testid="retry-failed"]');
  const text = (id: string): string | undefined =>
    el().querySelector(`[data-testid="${id}"]`)?.textContent?.trim();

  beforeEach(() => {
    index = vi.fn();
  });

  afterEach(() => fixture.destroy());

  it('has the Indexing heading and shows the status with the covered folder', async () => {
    await open(answerWith());
    expect(el().querySelector('h1')?.textContent?.trim()).toBe('Indexing');
    expect(text('index-state')).toContain('Finished at');
    expect(el().querySelector('[data-testid="index-roots"] code')?.textContent).toBe(
      '/srv/example/docs',
    );
  });

  it('has no retry button when no file failed, or the agent does not say', async () => {
    await open(answerWith({ filesToRetry: 0 }));
    expect(button()).toBeNull();
    fixture.destroy();
    TestBed.resetTestingModule();
    await open(answerWith());
    expect(button()).toBeNull();
  });

  it('offers "Retry failed files" with the number of files', async () => {
    await open(answerWith({ filesToRetry: 7 }));
    expect(button()?.textContent?.trim()).toBe('Retry failed files (7)');
    expect(button()?.disabled).toBe(false);
  });

  it.each([
    [undefined, true],
    [true, true],
    [false, false],
  ])('names OCR in the hint unless scans cannot be read (%s) (#486)', async (available, named) => {
    await open(answerWith({ filesToRetry: 7, ocrAvailable: available }));
    const hint = el().querySelector('#retry-hint')!.textContent!;
    expect(hint.includes('OCR')).toBe(named);
    expect(hint).toContain('LibreOffice');
    expect(hint).toContain('raised a limit');
  });

  it('asks for a run that retries the failed files, and says how many it reads again', async () => {
    index.mockResolvedValue({ index: 'started', filesToRetry: 7, status: 202 });
    await open(answerWith({ filesToRetry: 7 }));

    button()!.click();
    await fixture.whenStable();
    fixture.detectChanges();

    expect(index).toHaveBeenCalledTimes(1);
    expect(index).toHaveBeenCalledWith(undefined, { retryFailed: true });
    expect(text('retry-answer')).toBe('Indexing started: 7 failed files are read again.');
    expect(text('retry-error')).toBeUndefined();
  });

  it('says so when a run already goes', async () => {
    index.mockResolvedValue({ index: 'already-running', status: 200 });
    await open(answerWith({ filesToRetry: 2 }));

    button()!.click();
    await fixture.whenStable();
    fixture.detectChanges();

    expect(text('retry-answer')).toContain('already running');
  });

  it('is disabled while a run is going', async () => {
    await open(answerWith({ filesToRetry: 2, state: 'running' }));
    expect(button()?.disabled).toBe(true);
    expect(text('retry-running')).toContain('Indexing is running');
  });

  it("shows the server's reason when the retry is refused", async () => {
    index.mockRejectedValue(
      new SetupApiError(409, i18nText('setup.errors.not_ready'), 'not_ready', 'x cannot retry'),
    );
    await open(answerWith({ filesToRetry: 2 }));

    button()!.click();
    await fixture.whenStable();
    fixture.detectChanges();

    expect(el().querySelector('[data-testid="retry-error"]')?.getAttribute('role')).toBe('alert');
    expect(text('retry-error-message')).toBe('x cannot retry');
    expect(text('retry-answer')).toBeUndefined();
  });

  it('points to the command when the setup routes do not exist (sign-in is on)', async () => {
    index.mockRejectedValue(new SetupApiError(404, i18nText('errors.notFound')));
    await open(answerWith({ filesToRetry: 2 }));

    button()!.click();
    await fixture.whenStable();
    fixture.detectChanges();

    expect(text('retry-error')).toContain('polder index --retry-failed');
  });
});
