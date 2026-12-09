/**
 * Polling of a project's document status, shared by the project page and the
 * chat composer's upload chips.
 *
 * A {@link ProjectStatusPoller} asks `GET /api/projects/:pid` every
 * PROJECT_POLL_INTERVAL_MS for as long as its owner says there is something to
 * wait for (`shouldPoll`), and stops when there is not, or when it is
 * destroyed. A failed refresh is reported (`onFailed`) and polling goes on; a
 * project that is gone ends it (`onGone`). The owner calls `markChanged()`
 * after it changed the documents itself (an upload, a delete): a poll that
 * started before that is stale and its result is not handed on, so a new row
 * never flickers away.
 */

import { HttpErrorResponse } from '@angular/common/http';
import { InjectionToken, Service, inject } from '@angular/core';
import type { ProjectDetailResponse } from '@polder-ai/shared-types';
import { firstValueFrom } from 'rxjs';

import { bodyCode } from '../i18n/error-texts';
import { ProjectsService } from './projects.service';

/** How often the status of the documents is asked for while one is still being processed. */
export const PROJECT_POLL_INTERVAL_MS = new InjectionToken<number>('PROJECT_POLL_INTERVAL_MS', {
  providedIn: 'root',
  factory: () => 2000,
});

export interface ProjectPollerOptions {
  /** The project to poll; a poll that comes back for another one is dropped. */
  projectId: () => string;
  /** True while some document of the project still changes by itself. */
  shouldPoll: () => boolean;
  /** A fresh answer. Not called for a stale one (see `markChanged`). */
  onDetail: (detail: ProjectDetailResponse) => void;
  /** The project does not exist (any more); polling has stopped. */
  onGone: (error: HttpErrorResponse) => void;
  /** Whether the last refresh failed; polling goes on either way. */
  onFailed: (failed: boolean) => void;
}

export class ProjectStatusPoller {
  private timer: ReturnType<typeof setTimeout> | null = null;
  private destroyed = false;
  /** Bumped by every change the owner makes itself; a poll started before it is stale. */
  private version = 0;

  constructor(
    private readonly projects: ProjectsService,
    private readonly intervalMs: number,
    private readonly options: ProjectPollerOptions,
  ) {}

  /** Plans the next poll when there is something to wait for; else polling stops. */
  schedule(): void {
    this.stop();
    if (this.destroyed || !this.options.shouldPoll()) {
      return;
    }
    this.timer = setTimeout(() => {
      this.timer = null;
      // Whatever was waited for may be gone by now (a chip taken away).
      if (this.options.shouldPoll()) {
        void this.poll();
      }
    }, this.intervalMs);
  }

  stop(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }

  /** The owner changed the documents itself: a poll in flight is now stale. */
  markChanged(): void {
    this.version++;
  }

  /** Asks now (and keeps polling afterwards while there is something to wait for). */
  async poll(): Promise<void> {
    this.stop();
    const id = this.options.projectId();
    const started = this.version;
    try {
      const detail = await firstValueFrom(this.projects.detail(id));
      if (this.destroyed || this.options.projectId() !== id) {
        return;
      }
      this.options.onFailed(false);
      if (this.version === started) {
        this.options.onDetail(detail);
      }
    } catch (err) {
      if (this.destroyed || this.options.projectId() !== id) {
        return;
      }
      if (err instanceof HttpErrorResponse && bodyCode(err.error) === 'project_not_found') {
        this.options.onGone(err);
        return;
      }
      this.options.onFailed(true);
    }
    this.schedule();
  }

  /** Stops for good: nothing is asked or handed on afterwards. */
  destroy(): void {
    this.destroyed = true;
    this.stop();
  }
}

@Service()
export class ProjectPollingService {
  private readonly projects = inject(ProjectsService);
  private readonly intervalMs = inject(PROJECT_POLL_INTERVAL_MS);

  create(options: ProjectPollerOptions): ProjectStatusPoller {
    return new ProjectStatusPoller(this.projects, this.intervalMs, options);
  }
}
