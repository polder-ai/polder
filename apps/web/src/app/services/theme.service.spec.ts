/**
 * Unit tests for `ThemeService`.
 *
 * Covers:
 *   - adopting the `data-theme` bootstrap script (public/theme-init.js) set before
 *     first paint (it wins over localStorage, so both always agree).
 *   - the fallback chain when no (valid) attribute is present:
 *     localStorage, then `prefers-color-scheme` (stubbed: jsdom has no
 *     `matchMedia`), then light.
 *   - `set()` keeping attribute, `color-scheme` and storage in step.
 */

import { TestBed } from '@angular/core/testing';

import { ThemeService } from './theme.service';

const STORAGE_KEY = 'polder.theme';

/**
 * Stands in for the OS setting: `(prefers-color-scheme: dark)` matches when
 * `dark` is true, every other query never matches.
 */
function stubPrefersColorScheme(dark: boolean): void {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (query: string) =>
      ({
        matches: dark && /prefers-color-scheme:\s*dark/.test(query),
        media: query,
        onchange: null,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        addListener: () => undefined,
        removeListener: () => undefined,
        dispatchEvent: () => false,
      }) as unknown as MediaQueryList,
  });
}

describe('ThemeService', () => {
  const root = document.documentElement;
  let savedTheme: string | null;
  let savedStored: string | null;
  let savedColorScheme: string;
  let matchMediaDescriptor: PropertyDescriptor | undefined;

  beforeEach(() => {
    savedTheme = root.getAttribute('data-theme');
    savedStored = localStorage.getItem(STORAGE_KEY);
    savedColorScheme = root.style.colorScheme;
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    root.removeAttribute('data-theme');
    localStorage.removeItem(STORAGE_KEY);
    TestBed.configureTestingModule({});
  });

  afterEach(() => {
    if (savedTheme === null) {
      root.removeAttribute('data-theme');
    } else {
      root.setAttribute('data-theme', savedTheme);
    }
    if (savedStored === null) {
      localStorage.removeItem(STORAGE_KEY);
    } else {
      localStorage.setItem(STORAGE_KEY, savedStored);
    }
    root.style.colorScheme = savedColorScheme;
    if (matchMediaDescriptor) {
      Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    } else {
      Reflect.deleteProperty(window, 'matchMedia');
    }
  });

  it('adopts the data-theme set by the bootstrap script', () => {
    root.dataset['theme'] = 'dark';

    const theme = TestBed.inject(ThemeService);

    expect(theme.theme()).toBe('dark');
    expect(root.getAttribute('data-theme')).toBe('dark');
    expect(root.style.colorScheme).toBe('dark');
  });

  it('prefers the data-theme attribute over localStorage', () => {
    root.dataset['theme'] = 'light';
    localStorage.setItem(STORAGE_KEY, 'dark');

    expect(TestBed.inject(ThemeService).theme()).toBe('light');
  });

  it('falls back to localStorage when the attribute is missing', () => {
    localStorage.setItem(STORAGE_KEY, 'dark');

    const theme = TestBed.inject(ThemeService);

    expect(theme.theme()).toBe('dark');
    expect(root.getAttribute('data-theme')).toBe('dark');
  });

  it('ignores an unknown attribute value and falls back to localStorage', () => {
    root.dataset['theme'] = 'sepia';
    localStorage.setItem(STORAGE_KEY, 'dark');

    expect(TestBed.inject(ThemeService).theme()).toBe('dark');
  });

  it('follows an OS dark preference without attribute or stored choice', () => {
    stubPrefersColorScheme(true);

    const theme = TestBed.inject(ThemeService);

    expect(theme.theme()).toBe('dark');
    expect(root.getAttribute('data-theme')).toBe('dark');
    expect(root.style.colorScheme).toBe('dark');
  });

  it('stays light when the OS does not prefer dark', () => {
    stubPrefersColorScheme(false);

    expect(TestBed.inject(ThemeService).theme()).toBe('light');
  });

  it('prefers the stored choice over an OS dark preference', () => {
    stubPrefersColorScheme(true);
    localStorage.setItem(STORAGE_KEY, 'light');

    expect(TestBed.inject(ThemeService).theme()).toBe('light');
  });

  it('falls back to light where matchMedia does not exist', () => {
    // Shadows whatever the environment provides, so this holds in any runner.
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: undefined,
    });

    expect(TestBed.inject(ThemeService).theme()).toBe('light');
  });

  it('set() updates the attribute, color-scheme and stored choice together', () => {
    root.dataset['theme'] = 'light';
    const theme = TestBed.inject(ThemeService);

    theme.set('dark');

    expect(theme.theme()).toBe('dark');
    expect(root.getAttribute('data-theme')).toBe('dark');
    expect(root.style.colorScheme).toBe('dark');
    expect(localStorage.getItem(STORAGE_KEY)).toBe('dark');
  });
});
