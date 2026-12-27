/**
 * Behaviour spec for `OcrSwitchComponent` ("Read scanned documents (OCR)", #472): it shows the
 * state the documents agent reports, turns OCR off and on through the setup job, waits for the
 * restarted agent, names a failed restart or a refusal, and has no switch when the agent's own
 * configuration says off. The index status and the setup API are stubs. Runs zoneless.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { IndexStatus, IndexStatusResponse, SetupJob } from '@polder-ai/shared-types';
import { vi } from 'vitest';

import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { i18nText } from '../../i18n/i18n-text';
import { LanguageService } from '../../i18n/language.service';
import { BrandingService } from '../../services/branding.service';
import { IndexStatusService } from '../../services/index-status.service';
import { SetupApiError, SetupApiService } from '../setup/setup-api.service';
import { SETUP_POLL_INTERVALS } from '../setup/setup.state';
import { OcrSwitchComponent, REFRESH_TRIES } from './ocr-switch.component';

const UNAVAILABLE: IndexStatusResponse = { agent: 'unavailable', status: null };

function says(over: Partial<IndexStatus>): IndexStatusResponse {
  return {
    agent: 'ok',
    status: {
      phase: null,
      filesDone: null,
      filesTotal: null,
      failed: 0,
      roots: [],
      lastRun: null,
      ...over,
    },
  };
}

const ON = says({ ocrAvailable: true, ocrSwitch: 'on' });
const OFF = says({ ocrAvailable: false, ocrSwitch: 'off' });

function job(over: Partial<SetupJob>): SetupJob {
  return {
    id: 'job-1',
    kind: 'ocr',
    state: 'succeeded',
    progress: null,
    result: null,
    error: null,
    startedAt: null,
    endedAt: null,
    ...over,
  };
}

describe('OcrSwitchComponent', () => {
  let fixture: ComponentFixture<OcrSwitchComponent>;
  let status: ReturnType<typeof vi.fn>;
  let ocr: ReturnType<typeof vi.fn>;
  let readJob: ReturnType<typeof vi.fn>;

  /** Waits until the component neither changes the setting nor asks for the state any more. */
  async function settle(): Promise<void> {
    // Not a fixed time: a timer of 1 ms takes up to 16 ms on Windows, and longer under load.
    const { busy, loading } = fixture.componentInstance as unknown as {
      busy: () => boolean;
      loading: () => boolean;
    };
    await vi.waitFor(() => expect([busy(), loading()]).toEqual([false, false]), 5000);
    fixture.detectChanges();
    await fixture.whenStable();
  }

  async function open(answer: IndexStatusResponse, lang: 'en' | 'nl' = 'en'): Promise<void> {
    status.mockResolvedValue(answer);
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        { provide: SETUP_POLL_INTERVALS, useValue: { status: 1, job: 1 } },
        { provide: BrandingService, useValue: { name: () => 'AcmeGPT' } },
        { provide: IndexStatusService, useValue: { status } },
        { provide: SetupApiService, useValue: { ocr, job: readJob } },
      ],
    });
    if (lang !== 'en') TestBed.inject(LanguageService).set(lang);
    fixture = TestBed.createComponent(OcrSwitchComponent);
    fixture.detectChanges();
    await settle();
  }

  const q = <T extends HTMLElement>(id: string): T | null =>
    (fixture.nativeElement as HTMLElement).querySelector<T>(`[data-testid="${id}"]`);
  const text = (id: string): string => (q(id)?.textContent ?? '').replace(/\s+/g, ' ').trim();

  beforeEach(() => {
    status = vi.fn();
    ocr = vi.fn().mockResolvedValue({ id: 'job-1', kind: 'ocr', state: 'running' });
    readJob = vi.fn();
  });

  afterEach(() => {
    fixture.destroy();
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it.each([
    [ON, 'On. Scans are read while indexing.', 'ocr-off'],
    [says({ ocrAvailable: false, ocrSwitch: 'on' }), 'no Tesseract', 'ocr-off'],
    [OFF, 'Off. Scans are not read.', 'ocr-on'],
    [says({ ocrAvailable: false, ocrSwitch: 'config_off' }), 'parsers.ocr.enabled: false', null],
  ])('shows the state the agent reports (%#)', async (answer, state, button) => {
    await open(answer);
    expect(text('ocr-state')).toContain(state);
    for (const id of ['ocr-on', 'ocr-off']) expect(q(id) !== null).toBe(id === button);
    expect(text('ocr-after')).toContain('scans in a project must be added again');
    expect(text('ocr-after')).toContain('text that was already read stays');
  });

  it('turns OCR off, waits for the restarted agent, and says what happened', async () => {
    await open(ON);
    readJob.mockResolvedValue(
      job({ result: { enabled: false, restarted: ['filesystem-agent'] } as SetupJob['result'] }),
    );
    // The agent is still starting, then answers with its old state once, then with the new one.
    status.mockReset();
    status.mockResolvedValueOnce(UNAVAILABLE).mockResolvedValueOnce(ON).mockResolvedValue(OFF);

    q('ocr-off')!.click();
    await settle();

    expect(ocr.mock.calls.map((c) => c[0])).toEqual([{ enabled: false }]);
    expect(text('ocr-outcome')).toContain('Reading scans is off. The documents agent restarted');
    expect(document.activeElement).toBe(q('ocr-outcome'));
    expect(status).toHaveBeenCalledTimes(3);
    expect(text('ocr-state')).toBe('Off. Scans are not read.');
    expect(q('ocr-on')).not.toBeNull();
  });

  it('says so when it was turned on but no Tesseract is found', async () => {
    await open(OFF);
    readJob.mockResolvedValue(
      job({ result: { enabled: true, restarted: ['filesystem-agent'] } as SetupJob['result'] }),
    );
    status.mockResolvedValue(says({ ocrAvailable: false, ocrSwitch: 'on' }));

    q('ocr-on')!.click();
    await settle();

    expect(text('ocr-state')).toContain('scans are not read: no Tesseract');
  });

  it('says that Polder must restart when the agent did not', async () => {
    await open(ON);
    readJob.mockResolvedValue(
      job({
        state: 'failed',
        error: 'The setting for scanned documents is saved, but ...',
        errorCode: 'ocr_restart_failed',
        progress: { step: 'restart' } as SetupJob['progress'],
      }),
    );

    q('ocr-off')!.click();
    await settle();

    expect(text('ocr-outcome')).toContain('The setting is saved');
    expect(text('ocr-outcome')).toContain('Restart AcmeGPT');
  });

  it('shows a refusal and leaves the state as it is', async () => {
    ocr.mockRejectedValue(new SetupApiError(409, i18nText('setup.errors.busy'), 'busy', null));
    await open(ON);

    q('ocr-off')!.click();
    await settle();

    expect(q('ocr-error')!.getAttribute('role')).toBe('alert');
    expect(text('ocr-state')).toContain('On.');
    expect(q<HTMLButtonElement>('ocr-off')!.disabled).toBe(false);
  });

  it('stops asking after a while when the agent does not answer, and offers to check again', async () => {
    await open(UNAVAILABLE);
    expect(status).toHaveBeenCalledTimes(REFRESH_TRIES);
    expect(text('ocr-state')).toContain('is not known');

    status.mockResolvedValue(OFF);
    q('ocr-check')!.click();
    await settle();
    expect(text('ocr-state')).toBe('Off. Scans are not read.');
  });

  it('speaks Dutch', async () => {
    await open(ON, 'nl');
    expect(text('ocr')).toContain('Gescande documenten lezen (OCR)');
    expect(text('ocr-state')).toBe('Aan. Scans worden gelezen tijdens het indexeren.');
    expect(text('ocr-off')).toBe('Uitzetten');
  });
});
