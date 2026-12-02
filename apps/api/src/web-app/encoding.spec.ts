/**
 * The content negotiation rules for precompressed web app files (encoding.ts): which coding a
 * client gets for its Accept-Encoding, which request paths name a variant file, and which paths
 * resolve inside the web root.
 */

import { join } from 'node:path';

import { isVariantRequest, preferredCodings, resolveInRoot } from './encoding';

describe('preferredCodings', () => {
  it.each<[string | undefined, string[]]>([
    [undefined, []],
    ['', []],
    ['   ', []],
    // Browsers list gzip first; Brotli still wins the tie.
    ['gzip, deflate, br', ['br', 'gzip']],
    ['gzip, deflate, br, zstd', ['br', 'gzip']],
    ['br', ['br']],
    ['gzip', ['gzip']],
    ['br;q=0.5, gzip', ['gzip', 'br']],
    ['gzip;q=0, br', ['br']],
    ['*', ['br', 'gzip']],
    ['*;q=0.5, gzip;q=0', ['br']],
    ['identity', []],
    ['br;q=0.4, identity;q=0.8', []],
    ['br;q=0.8, identity;q=0.8', ['br']],
    ['br, identity;q=0', ['br']],
    ['identity;q=0', []],
    ['BR', ['br']],
    ['GZip;Q=0.5', ['gzip']],
    ['x-gzip', ['gzip']],
    ['br;q=abc', []],
    ['br;q=1.5', []],
    ['br;q=0.1234', []],
    ['br;q=', []],
    ['br;q=-0', []],
    ['br;q=abc, gzip', ['gzip']],
    ['deflate', []],
    ['deflate, *;q=0', []],
    ['br;q=1.000, gzip;q=0.999', ['br', 'gzip']],
    // A repeated coding: the first entry counts.
    ['br;q=0, br', []],
    ['  gzip ;  q=0.5 ,br ; q=0.2,, ', ['gzip', 'br']],
    ['\tbr\t,\tgzip', ['br', 'gzip']],
  ])('preferredCodings(%p) is %p', (header, expected) => {
    expect(preferredCodings(header)).toEqual(expected);
  });
});

describe('isVariantRequest', () => {
  it.each([
    ['/main-OJDPMN2R.js.br', true],
    ['/main-OJDPMN2R.js.gz', true],
    ['/main-OJDPMN2R.js.BR', true],
    ['/index.html.Gz', true],
    ['/x.js.br.', true],
    ['/x.js.br ', true],
    ['/x.js.br. . ', true],
    ['/x.js.br\\', true],
    ['/x.js.br::$DATA', true],
    ['/x.js:stream', true],
    ['/x.js', false],
    ['/index.html', false],
    ['/admin/roles', false],
    ['/', false],
    // Only the last segment counts.
    ['/media.br/x.js', false],
    ['/brotli', false],
    ['/x.brx', false],
    // A colon only counts next to a dot: dotless deep links stay client-side routes.
    ['/threads/a:b', false],
    ['/x:y', false],
    ['/CON:', false],
    ['/a:b.', true],
  ])('isVariantRequest(%p) is %p', (path, expected) => {
    expect(isVariantRequest(path)).toBe(expected);
  });

  it('takes linear time on a long run of trailing characters', () => {
    // A backtracking `[. \\]+$` takes seconds on this: every start position scans to the end.
    const path = `/${'.'.repeat(32_768)}x`;
    const started = performance.now();

    expect(isVariantRequest(path)).toBe(false);
    expect(performance.now() - started).toBeLessThan(50);
  });
});

describe('resolveInRoot', () => {
  const root = join('srv', 'web', 'browser');

  it.each([
    ['/main-OJDPMN2R.js', join(root, 'main-OJDPMN2R.js')],
    ['/i18n/en/common.json', join(root, 'i18n', 'en', 'common.json')],
    ['index.html', join(root, 'index.html')],
    ['//media//font.woff2', join(root, 'media', 'font.woff2')],
  ])('resolveInRoot(root, %p) is under the root', (path, expected) => {
    expect(resolveInRoot(root, path)).toBe(expected);
  });

  it.each([
    '/../outside.js',
    '/media/../../outside.js',
    '/..',
    '/./main.js',
    '/.env',
    '/media/.hidden.js',
    '/..\\outside.js',
    '/media\\x.js',
    '/C:/outside.js',
    '/x.js::$DATA',
    '/x.js\0.png',
    '/',
    '',
  ])('resolveInRoot(root, %p) is null', (path) => {
    expect(resolveInRoot(root, path)).toBeNull();
  });
});
