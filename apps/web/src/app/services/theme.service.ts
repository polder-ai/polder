/**
 * Light/dark theme manager.
 *
 * The bootstrap script `public/theme-init.js` (loaded by `index.html`)
 * resolves the theme before first paint and sets `data-theme` on `<html>`;
 * on construction we adopt
 * that value, so the two can never disagree. Without it (tests, script
 * blocked) we read the persisted choice from localStorage and fall back to
 * the OS-level `prefers-color-scheme` media query. Toggling updates the
 * `data-theme` attribute on `<html>` so all CSS-vars from
 * `styles/tokens.css` switch atomically, plus `color-scheme` so native
 * controls and scrollbars follow the chosen theme rather than the OS.
 */

import { Service, signal } from '@angular/core';

export type Theme = 'light' | 'dark';

const STORAGE_KEY = 'polder.theme';

@Service()
export class ThemeService {
  readonly theme = signal<Theme>('light');

  constructor() {
    this.theme.set(this.detectInitialTheme());
    this.applyTheme(this.theme());
  }

  toggle(): void {
    const next: Theme = this.theme() === 'light' ? 'dark' : 'light';
    this.set(next);
  }

  set(value: Theme): void {
    this.theme.set(value);
    this.applyTheme(value);
    try {
      localStorage.setItem(STORAGE_KEY, value);
    } catch {
      // localStorage may be unavailable (private mode, sandboxed iframe) — non-fatal.
    }
  }

  private detectInitialTheme(): Theme {
    // Set by public/theme-init.js; same resolution order as below.
    if (typeof document !== 'undefined') {
      const preset = document.documentElement.dataset['theme'];
      if (preset === 'light' || preset === 'dark') {
        return preset;
      }
    }
    try {
      const stored = localStorage.getItem(STORAGE_KEY);
      if (stored === 'light' || stored === 'dark') {
        return stored;
      }
    } catch {
      // ignore
    }
    if (
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-color-scheme: dark)').matches
    ) {
      return 'dark';
    }
    return 'light';
  }

  private applyTheme(value: Theme): void {
    if (typeof document === 'undefined') {
      return;
    }
    document.documentElement.setAttribute('data-theme', value);
    // theme-init.js pins color-scheme too; keep it in step on toggle.
    document.documentElement.style.colorScheme = value;
  }
}
