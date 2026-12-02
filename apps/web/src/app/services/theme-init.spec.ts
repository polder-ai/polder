/**
 * `public/theme-init.js`, the script `index.html` runs before the first paint:
 * besides the theme and the language, it applies the last branding
 * BrandingService cached (title, splash label, brand colors, an uploaded
 * logo's favicons and splash image), skips anything malformed, and still
 * works when storage is missing or blocked. Also checks that `index.html`
 * itself names no product other than the default, and wires the icons, the
 * manifest and the splash image so nothing waits for the DOM.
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

/** The icon links of index.html, as theme-init.js finds them in <head>. */
const HEAD_LINKS =
  '<link rel="icon" type="image/svg+xml" href="favicon.svg">' +
  '<link rel="apple-touch-icon" href="apple-touch-icon.png">' +
  '<link rel="manifest" href="api/branding/manifest.webmanifest">';

/** [sizes, type, href] of every icon link, in document order. */
function icons(): (string | null)[][] {
  return Array.from(document.head.querySelectorAll('link[rel="icon"]')).map((l) => [
    l.getAttribute('sizes'),
    l.getAttribute('type'),
    l.getAttribute('href'),
  ]);
}

function touchIcon(): string | null | undefined {
  return document.head.querySelector('link[rel="apple-touch-icon"]')?.getAttribute('href');
}

describe('theme-init.js', () => {
  let splash: HTMLElement;

  beforeEach(() => {
    document.title = 'Polder AI';
    // Specs share one document: one that ran BrandingService may have left favicon links in
    // <head>, and theme-init.js would rewrite that stale link instead of these.
    for (const link of Array.from(document.head.querySelectorAll('link'))) link.remove();
    document.head.insertAdjacentHTML('beforeend', HEAD_LINKS);
    splash = document.createElement('div');
    splash.id = 'splash-screen';
    splash.setAttribute('aria-label', 'Polder AI');
    document.body.append(splash);
  });

  afterEach(() => {
    splash.remove();
    for (const link of Array.from(document.head.querySelectorAll('link'))) link.remove();
    const root = document.documentElement;
    root.removeAttribute('style');
    root.removeAttribute('data-theme');
  });

  it('points the favicons, the apple-touch icon and the splash at a cached logo', () => {
    const logoId = '0123456789abcdef0123456789abcdef';
    const vars = brandingVars(DEFAULT_BRANDING);
    run(storageWith(JSON.stringify({ name: 'Acme Docs', vars, logoId })));

    const assets = `/api/branding/assets/${logoId}/`;
    expect(icons()).toEqual([
      ['16x16', 'image/png', `${assets}favicon-16.png`],
      ['32x32', 'image/png', `${assets}favicon-32.png`],
    ]);
    expect(touchIcon()).toBe(`${assets}apple-touch-icon.png`);
    expect(document.documentElement.style.getPropertyValue('--pl-splash-image')).toBe(
      `url("${assets}icon-192.png")`,
    );
    // Same origin: the manifest link stays as index.html wrote it.
    expect(document.head.querySelector('link[rel="manifest"]')?.getAttribute('href')).toBe(
      'api/branding/manifest.webmanifest',
    );
  });

  it.each([
    ['upper case', '0123456789ABCDEF0123456789ABCDEF'],
    ['too short', 'abc'],
    ['too long', 'a'.repeat(33)],
    ['a path', '../../admin-token'],
    ['a URL', 'https://example.com/logo.png'],
    ['a CSS escape', `${'a'.repeat(32)}") ; background: url("https://example.com/x`],
    ['a number', 42],
    ['null', null],
  ])('ignores a malformed cached logo id (%s): the default icons stay', (_label, logoId) => {
    run(storageWith(JSON.stringify({ name: 'Acme Docs', logoId })));
    expect(icons()).toEqual([[null, 'image/svg+xml', 'favicon.svg']]);
    expect(touchIcon()).toBe('apple-touch-icon.png');
    expect(document.documentElement.style.getPropertyValue('--pl-splash-image')).toBe('');
    // The rest of the cache still applies.
    expect(document.title).toBe('Acme Docs');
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

  it('shows the splash image through a CSS variable, with the Polder mark as fallback', () => {
    expect(INDEX_HTML).toContain("var(--pl-splash-image, url('images/polder-mark.svg'))");
    const splash = /<div id="splash-screen"[\s\S]*?<\/div>\s*<pl-root>/.exec(INDEX_HTML)?.[0] ?? '';
    expect(splash).toContain('class="splash-mark"');
    expect(splash).not.toContain('<img');
  });

  it('declares the icons and the manifest before theme-init.js, which rewrites them', () => {
    const script = INDEX_HTML.indexOf('<script src="theme-init.js">');
    for (const link of [
      '<link rel="icon" type="image/svg+xml" href="favicon.svg" />',
      '<link rel="apple-touch-icon" href="apple-touch-icon.png" />',
      '<link rel="manifest" href="api/branding/manifest.webmanifest" />',
    ]) {
      const at = INDEX_HTML.indexOf(link);
      expect(at, link).toBeGreaterThan(-1);
      expect(at, link).toBeLessThan(script);
    }
  });
});
