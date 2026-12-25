/**
 * Whether this browser shows the cow on the start screen.
 *
 * On by default; "Hide the cow" is remembered in localStorage, per browser
 * like the theme. The administrator's switch for everyone (`branding.mascot`)
 * is not here but in BrandingService, and wins: without it there is neither a
 * cow nor a button.
 */

import { Service, signal } from '@angular/core';

export const MASCOT_STORAGE_KEY = 'polder.mascot';

@Service()
export class MascotService {
  private readonly _shown = signal<boolean>(readShown());
  readonly shown = this._shown.asReadonly();

  set(shown: boolean): void {
    this._shown.set(shown);
    try {
      localStorage.setItem(MASCOT_STORAGE_KEY, shown ? 'on' : 'off');
    } catch {
      // Storage may be unavailable (private mode, sandbox): the choice then lasts for this page load.
    }
  }

  toggle(): void {
    this.set(!this._shown());
  }
}

function readShown(): boolean {
  try {
    return localStorage.getItem(MASCOT_STORAGE_KEY) !== 'off';
  } catch {
    return true;
  }
}
