/**
 * `public/theme-init.js`, the script `index.html` runs before the first paint:
 * besides the theme and the language, it applies the last branding
 * BrandingService cached (title, splash label, brand colors), skips anything
 * malformed, and still works when storage is missing or blocked. Also checks
 * that `index.html` itself names no product other than the default.
 */

import { readFileSync } from 'node:fs';

import { BRANDING_CACHE_KEY, DEFAULT_BRANDING, brandingVars } from './branding.service';

// `ng test` runs in apps/web.
const SCRIPT = readFileSync('public/theme-init.js', 'utf8');
const INDEX_HTML = readFileSync('src/index.html', 'utf8');

/** Runs the script with `storage` in place of `localStorage`. */
function run(storage: unknown): void {
  new Function('localStorage', SCRIPT)(storage);
}

function storageWith(value: string | null): Pick<Storage, 'getItem'> {
  return { getItem: (key) => (key === BRANDING_CACHE_KEY ? value : null) };
}

function domReady(): void {
  document.dispatchEvent(new Event('DOMContentLoaded'));
}

describe('theme-init.js', () => {
  let splash: HTMLElement;

  beforeEach(() => {
    document.title = 'Polder AI';
    splash = document.createElement('div');
    splash.id = 'splash-screen';
    splash.setAttribute('aria-label', 'Polder AI');
    document.body.append(splash);
  });

  afterEach(() => {
    splash.remove();
    const root = document.documentElement;
    root.removeAttribute('style');
    root.removeAttribute('data-theme');
  });

  it('applies the cached product name and brand colors before the app loads', () => {
    const branding = {
      ...DEFAULT_BRANDING,
      name: 'Acme Docs',
      primaryColor: { light: '#1d4ed8', dark: '#93c5fd' },
    };
    const vars = brandingVars(branding);
    run(storageWith(JSON.stringify({ name: 'Acme Docs', vars })));
    domReady();

    expect(document.title).toBe('Acme Docs');
    expect(splash.getAttribute('aria-label')).toBe('Acme Docs');
    const style = document.documentElement.style;
    for (const [name, value] of Object.entries(vars)) {
      expect(style.getPropertyValue(name)).toBe(value);
    }
    expect(style.getPropertyValue('--pl-brand-bg-light')).toBe('#f8fbfd');
  });

  it('skips malformed entries: other properties, non-colors, a non-string name', () => {
    run(
      storageWith(
        JSON.stringify({
          name: 42,
          vars: {
            '--pl-brand-accent-light': 'red; background: url(https://example.com/x)',
            '--pl-bg': '#000000',
            '--pl-brand-secondary-dark': '#123456',
          },
        }),
      ),
    );
    domReady();
    const style = document.documentElement.style;
    expect(style.getPropertyValue('--pl-brand-accent-light')).toBe('');
    expect(style.getPropertyValue('--pl-bg')).toBe('');
    expect(style.getPropertyValue('--pl-brand-secondary-dark')).toBe('#123456');
    expect(document.title).toBe('Polder AI');
    expect(splash.getAttribute('aria-label')).toBe('Polder AI');
  });

  it.each([
    ['without localStorage', undefined],
    [
      'when reading storage throws',
      {
        getItem: () => {
          throw new DOMException('denied', 'SecurityError');
        },
      },
    ],
    ['with no cached branding', storageWith(null)],
    ['with a broken cache', storageWith('{not json')],
  ])('keeps the defaults %s and still sets the theme', (_label, storage) => {
    expect(() => run(storage)).not.toThrow();
    domReady();
    expect(document.title).toBe('Polder AI');
    expect(splash.getAttribute('aria-label')).toBe('Polder AI');
    expect(document.documentElement.style.getPropertyValue('--pl-brand-accent-light')).toBe('');
    expect(['light', 'dark']).toContain(document.documentElement.dataset['theme']);
  });
});

describe('index.html', () => {
  it('names the default product in the title and on the splash, and no product without script', () => {
    expect(INDEX_HTML).toContain('<title>Polder AI</title>');
    expect(INDEX_HTML).toContain('id="splash-screen" role="status" aria-label="Polder AI"');
    const noscript = /<noscript>([\s\S]*?)<\/noscript>/.exec(INDEX_HTML)?.[1] ?? '';
    expect(noscript).toContain('needs JavaScript');
    expect(noscript).not.toContain('Polder');
  });

  it('paints the splash in the cached brand background', () => {
    expect(INDEX_HTML).toContain('var(--pl-brand-bg-light, #fafbf8)');
    expect(INDEX_HTML).toContain('var(--pl-brand-bg-dark, #111a16)');
  });
});
