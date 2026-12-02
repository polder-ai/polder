/**
 * Shared minute clock for relative-time labels ("5 min ago").
 *
 * A label that only depends on the passage of time has no event to re-render
 * it (zoneless, nothing else refreshes it). Views read `minuteTick()` instead
 * of calling `Date.now()` from the template: the signal moves forward once a
 * minute, which re-renders exactly the views that show such labels.
 *
 * One interval serves every consumer. It starts with the first one and is
 * cleared when the last one is destroyed, so nothing ticks while no relative
 * time is on screen (e.g. on the admin pages). The signal write alone
 * schedules the render.
 */

import { DestroyRef, Service, type Signal, inject, signal } from '@angular/core';

const MINUTE_MS = 60_000;

@Service()
export class ClockService {
  private readonly _now = signal<number>(Date.now());
  private timer: ReturnType<typeof setInterval> | null = null;
  private consumers = 0;

  /**
   * Current time (epoch millis), refreshed every minute while the calling
   * view lives. Call it from an injection context, e.g. a component field.
   */
  minuteTick(): Signal<number> {
    inject(DestroyRef).onDestroy(() => this.release());
    this.consumers++;
    if (this.timer === null) {
      this._now.set(Date.now());
      this.timer = setInterval(() => this._now.set(Date.now()), MINUTE_MS);
    }
    return this._now.asReadonly();
  }

  private release(): void {
    this.consumers--;
    if (this.consumers === 0 && this.timer !== null) {
      clearInterval(this.timer);
      this.timer = null;
    }
  }
}
