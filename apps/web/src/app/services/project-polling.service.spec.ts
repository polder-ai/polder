/**
 * Spec for the shared project status poller (ProjectPollingService): it asks
 * for the project every interval while its owner has something to wait for and
 * not after; a refresh that started before the owner changed the documents
 * itself is not handed on (a new row never flickers away); a failed refresh is
 * reported and polling goes on; a vanished project ends it; destroying it
 * silences it. Fake timers and HttpTestingController.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type { Project, ProjectDetailResponse } from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import {
  PROJECT_POLL_INTERVAL_MS,
  type ProjectPollerOptions,
  ProjectPollingService,
} from './project-polling.service';

const PID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const URL_ = `${environment.apiBaseUrl}/api/projects/${PID}`;
const INTERVAL = 500;

const PROJECT: Project = {
  id: PID,
  name: 'Contracts',
  createdAt: 1,
  updatedAt: 1,
  documentCount: 0,
  totalBytes: 0,
};
const DETAIL: ProjectDetailResponse = { project: PROJECT, documents: [] };

describe('ProjectPollingService', () => {
  let http: HttpTestingController;
  let pending: boolean;
  let details: ProjectDetailResponse[];
  let failures: boolean[];
  let gone: number;

  function create(): ReturnType<ProjectPollingService['create']> {
    const options: ProjectPollerOptions = {
      projectId: () => PID,
      shouldPoll: () => pending,
      onDetail: (detail) => details.push(detail),
      onGone: () => gone++,
      onFailed: (failed) => failures.push(failed),
    };
    return TestBed.inject(ProjectPollingService).create(options);
  }

  /** Lets the timer fire and the request settle. */
  async function tick(): Promise<void> {
    await vi.advanceTimersByTimeAsync(INTERVAL);
  }

  beforeEach(() => {
    vi.useFakeTimers();
    pending = true;
    details = [];
    failures = [];
    gone = 0;
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: PROJECT_POLL_INTERVAL_MS, useValue: INTERVAL },
      ],
    });
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    http.verify();
    vi.useRealTimers();
  });

  it('polls every interval while something is pending, and stops when nothing is', async () => {
    const poller = create();
    poller.schedule();
    http.expectNone(URL_);
    await tick();
    http.expectOne(URL_).flush(DETAIL);
    await vi.advanceTimersByTimeAsync(0);
    expect(details).toHaveLength(1);
    // Still pending: the next poll is planned.
    await tick();
    pending = false;
    http.expectOne(URL_).flush(DETAIL);
    await vi.advanceTimersByTimeAsync(0);
    expect(details).toHaveLength(2);
    await tick();
    http.expectNone(URL_);
    poller.destroy();
  });

  it('does not poll at all when nothing is pending', async () => {
    pending = false;
    create().schedule();
    await tick();
    http.expectNone(URL_);
  });

  it('does not ask when what it waited for is gone by the time the timer fires', async () => {
    const poller = create();
    poller.schedule();
    pending = false;
    await tick();
    http.expectNone(URL_);
    poller.destroy();
  });

  it('drops a refresh that started before the owner changed the documents itself', async () => {
    const poller = create();
    poller.schedule();
    await tick();
    const req = http.expectOne(URL_);
    poller.markChanged();
    req.flush(DETAIL);
    await vi.advanceTimersByTimeAsync(0);
    expect(details).toEqual([]);
    poller.destroy();
  });

  it('reports a failed refresh, keeps polling, and reports the recovery', async () => {
    const poller = create();
    poller.schedule();
    await tick();
    http.expectOne(URL_).flush('boom', { status: 500, statusText: 'Server Error' });
    await vi.advanceTimersByTimeAsync(0);
    expect(failures).toEqual([true]);
    await tick();
    http.expectOne(URL_).flush(DETAIL);
    await vi.advanceTimersByTimeAsync(0);
    expect(failures).toEqual([true, false]);
    expect(details).toHaveLength(1);
    poller.destroy();
  });

  it('ends when the project is gone', async () => {
    const poller = create();
    poller.schedule();
    await tick();
    http
      .expectOne(URL_)
      .flush({ code: 'project_not_found' }, { status: 404, statusText: 'Not Found' });
    await vi.advanceTimersByTimeAsync(0);
    expect(gone).toBe(1);
    await tick();
    http.expectNone(URL_);
  });

  it('is silent once destroyed', async () => {
    const poller = create();
    poller.schedule();
    poller.destroy();
    await tick();
    http.expectNone(URL_);
    expect(details).toEqual([]);
  });
});
