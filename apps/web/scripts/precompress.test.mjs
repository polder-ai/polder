/**
 * Tests for `precompress.mjs`.
 *
 * Run the script as a child process against temporary directories; nothing outside the temp
 * directory is touched and no network is used.
 */

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import {
  lstatSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  symlinkSync,
  utimesSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, beforeEach, describe, it } from 'node:test';
import { fileURLToPath } from 'node:url';
import { randomBytes } from 'node:crypto';
import { brotliDecompressSync, gunzipSync } from 'node:zlib';

const SCRIPT = fileURLToPath(new URL('./precompress.mjs', import.meta.url));
const roots = [];

/** Compressible text: far above the size floor and well below 90% when compressed. */
const TEXT = 'export const polder = "local first";\n'.repeat(200);

function run(...args) {
  return spawnSync(process.execPath, [SCRIPT, ...args], { encoding: 'utf8' });
}

/** Names of all files below `dir`, relative, sorted. */
function listing(dir, prefix = '') {
  const names = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const rel = prefix + entry.name;
    if (entry.isDirectory()) names.push(...listing(join(dir, entry.name), `${rel}/`));
    else names.push(rel);
  }
  return names.sort();
}

describe('precompress', () => {
  let dir;

  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), 'precompress-'));
    roots.push(dir);
    writeFileSync(join(dir, 'index.html'), '<!doctype html>\n' + '<p>hello</p>\n'.repeat(200));
    writeFileSync(join(dir, 'main-ABC123.js'), TEXT);
  });

  after(() => {
    for (const root of roots) rmSync(root, { recursive: true, force: true });
  });

  it('skips small files and compresses large ones', () => {
    writeFileSync(join(dir, 'small.js'), 'a'.repeat(1023));
    writeFileSync(join(dir, 'main.js'), TEXT);
    writeFileSync(join(dir, 'image.png'), Buffer.alloc(5000));
    const result = run('--dir', dir);
    assert.equal(result.status, 0, result.stderr);
    const names = listing(dir);
    assert.ok(names.includes('main.js.br'));
    assert.ok(names.includes('main.js.gz'));
    assert.ok(names.includes('index.html.br'));
    assert.ok(!names.some((n) => n.startsWith('small.js.')));
    assert.ok(!names.some((n) => n.startsWith('image.png.')));
    assert.match(result.stdout, /precompress: 3 files, raw \d+ bytes, br \d+ bytes/);
  });

  it('handles the size floor and upper-case extensions', () => {
    writeFileSync(join(dir, 'edge.css'), 'a'.repeat(1024));
    writeFileSync(join(dir, 'UPPER.SVG'), '<svg>' + ' '.repeat(2000) + '</svg>');
    assert.equal(run('--dir', dir).status, 0);
    const names = listing(dir);
    assert.ok(names.includes('edge.css.br'));
    assert.ok(names.includes('UPPER.SVG.gz'));
  });

  it('keeps a variant only when it is at most 90% of the original', () => {
    writeFileSync(join(dir, 'random.json'), randomBytes(4096));
    writeFileSync(join(dir, 'text.json'), TEXT);
    assert.equal(run('--dir', dir).status, 0);
    const names = listing(dir);
    assert.ok(!names.includes('random.json.br'));
    assert.ok(!names.includes('random.json.gz'));
    assert.ok(names.includes('text.json.br'));
    assert.ok(names.includes('text.json.gz'));
  });

  it('writes variants that decompress to the original', () => {
    mkdirSync(join(dir, 'sub'));
    writeFileSync(join(dir, 'sub', 'app.js'), TEXT);
    assert.equal(run('--dir', dir).status, 0);
    const original = readFileSync(join(dir, 'sub', 'app.js'));
    assert.deepEqual(brotliDecompressSync(readFileSync(join(dir, 'sub', 'app.js.br'))), original);
    assert.deepEqual(gunzipSync(readFileSync(join(dir, 'sub', 'app.js.gz'))), original);
  });

  it('sets byte 9 of the gzip header to 0xff and leaves the gzip timestamp at zero', () => {
    writeFileSync(join(dir, 'app.js'), TEXT);
    assert.equal(run('--dir', dir).status, 0);
    const gz = readFileSync(join(dir, 'app.js.gz'));
    assert.equal(gz[9], 0xff);
    assert.deepEqual([...gz.subarray(4, 8)], [0, 0, 0, 0]);
  });

  it('produces identical bytes on a second run', () => {
    writeFileSync(join(dir, 'app.js'), TEXT);
    writeFileSync(join(dir, 'app.css'), TEXT);
    assert.equal(run('--dir', dir).status, 0);
    const first = listing(dir).map((n) => [n, readFileSync(join(dir, n))]);
    assert.equal(run('--dir', dir).status, 0);
    const second = listing(dir).map((n) => [n, readFileSync(join(dir, n))]);
    assert.deepEqual(second, first);
  });

  it('removes variants of an earlier run first', () => {
    writeFileSync(join(dir, 'app.js'), TEXT);
    writeFileSync(join(dir, 'gone.js.br'), 'stale');
    writeFileSync(join(dir, 'gone.css.gz'), 'stale');
    writeFileSync(join(dir, 'app.js.gz'), 'stale');
    assert.equal(run('--dir', dir).status, 0);
    const names = listing(dir);
    assert.ok(!names.includes('gone.js.br'));
    assert.ok(!names.includes('gone.css.gz'));
    assert.deepEqual(gunzipSync(readFileSync(join(dir, 'app.js.gz'))), Buffer.from(TEXT));
  });

  it('gives each variant the mtime of its original', () => {
    const when = new Date('2024-05-06T07:08:09Z');
    writeFileSync(join(dir, 'app.js'), TEXT);
    utimesSync(join(dir, 'app.js'), when, when);
    assert.equal(run('--dir', dir).status, 0);
    for (const suffix of ['.br', '.gz']) {
      assert.equal(statSync(join(dir, `app.js${suffix}`)).mtimeMs, when.getTime());
    }
  });

  it('keeps a variant in the second of an original modified just before a whole second', () => {
    // Stats.mtime rounds to the millisecond: copied as is, 0.9996 s would become the next second,
    // and the gateway would treat the variant as stale.
    const seconds = Date.parse('2024-05-06T07:08:09Z') / 1000 + 0.9996;
    writeFileSync(join(dir, 'app.js'), TEXT);
    utimesSync(join(dir, 'app.js'), seconds, seconds);
    assert.equal(run('--dir', dir).status, 0);
    const second = (path) => Math.floor(statSync(path).mtimeMs / 1000);
    for (const suffix of ['.br', '.gz']) {
      assert.equal(second(join(dir, `app.js${suffix}`)), second(join(dir, 'app.js')));
    }
  });

  it('refuses a directory without index.html and deletes nothing', () => {
    const other = mkdtempSync(join(tmpdir(), 'precompress-other-'));
    roots.push(other);
    writeFileSync(join(other, 'keep.js.br'), 'precious');
    const result = run('--dir', other);
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /index\.html/);
    assert.deepEqual(listing(other), ['keep.js.br']);
  });

  it('refuses unknown and positional arguments', () => {
    const cases = [
      ['--bogus'],
      [dir],
      ['--dir', dir, 'extra'],
      ['--dir'],
      ['--dir', dir, '--dir', dir],
      ['--check'],
      ['--check', dir, 'extra'],
      ['--check', dir, '--dir', dir],
    ];
    for (const args of cases) {
      const result = run(...args);
      assert.notEqual(result.status, 0, args.join(' '));
      assert.match(result.stderr, /usage/);
    }
    assert.ok(!listing(dir).some((n) => n.endsWith('.br')), 'nothing was written');
  });

  it('refuses a directory that is not a production build output', () => {
    const other = mkdtempSync(join(tmpdir(), 'precompress-nomain-'));
    roots.push(other);
    writeFileSync(join(other, 'index.html'), TEXT);
    writeFileSync(join(other, 'keep.js.br'), 'precious');
    const result = run('--dir', other);
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /main-\*\.js/);
    assert.deepEqual(listing(other), ['index.html', 'keep.js.br']);
  });

  it('gives no variants to images/, favicon.svg, and branding.json', () => {
    mkdirSync(join(dir, 'images'));
    writeFileSync(join(dir, 'images', 'logo.svg'), '<svg>' + ' '.repeat(3000) + '</svg>');
    writeFileSync(join(dir, 'favicon.svg'), '<svg>' + ' '.repeat(3000) + '</svg>');
    writeFileSync(join(dir, 'branding.json'), JSON.stringify({ name: ' '.repeat(3000) }));
    writeFileSync(join(dir, 'images', 'old.svg.br'), 'stale');
    assert.equal(run('--dir', dir).status, 0);
    assert.deepEqual(
      listing(dir).filter((n) => /\.(br|gz)$/.test(n)),
      ['index.html.br', 'index.html.gz', 'main-ABC123.js.br', 'main-ABC123.js.gz'],
    );
  });

  it('never writes through a symlink', (t) => {
    const outside = join(dir, '..', `outside-${process.pid}.txt`);
    writeFileSync(outside, 'untouched');
    roots.push(outside);
    try {
      symlinkSync(outside, join(dir, 'main-ABC123.js.br'));
    } catch {
      t.skip('symlinks are not available');
      return;
    }
    assert.equal(run('--dir', dir).status, 0);
    assert.equal(readFileSync(outside, 'utf8'), 'untouched');
    assert.ok(lstatSync(join(dir, 'main-ABC123.js.br')).isFile());
    assert.deepEqual(
      brotliDecompressSync(readFileSync(join(dir, 'main-ABC123.js.br'))),
      readFileSync(join(dir, 'main-ABC123.js')),
    );
  });

  describe('--check', () => {
    beforeEach(() => {
      writeFileSync(join(dir, 'app.js'), TEXT);
      assert.equal(run('--dir', dir).status, 0);
    });

    it('accepts a good build', () => {
      const result = run('--check', dir);
      assert.equal(result.status, 0, result.stderr);
      assert.match(result.stdout, /variants verified/);
    });

    it('catches a variant without an original', () => {
      writeFileSync(join(dir, 'orphan.js.br'), readFileSync(join(dir, 'app.js.br')));
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /orphan\.js\.br: no original/);
    });

    it('catches a variant of a type that is not compressed', () => {
      writeFileSync(join(dir, 'data.bin'), TEXT);
      writeFileSync(join(dir, 'data.bin.gz'), readFileSync(join(dir, 'app.js.gz')));
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /data\.bin\.gz/);
    });

    it('catches a variant that does not match its original', () => {
      writeFileSync(join(dir, 'app.js'), TEXT + '// changed\n');
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /app\.js\.(br|gz): does not match/);
    });

    it('catches a valid .br with trailing bytes', () => {
      const br = readFileSync(join(dir, 'app.js.br'));
      writeFileSync(join(dir, 'app.js.br'), Buffer.concat([br, br]));
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /app\.js\.br/);
    });

    it('catches a valid .gz with trailing bytes', () => {
      const gz = readFileSync(join(dir, 'app.js.gz'));
      writeFileSync(join(dir, 'app.js.gz'), Buffer.concat([gz, Buffer.from('hidden')]));
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /app\.js\.gz/);
    });

    it('catches a symlink anywhere, even to a good file', (t) => {
      mkdirSync(join(dir, 'sub'));
      try {
        symlinkSync(join(dir, 'app.js'), join(dir, 'sub', 'link.txt'));
      } catch {
        t.skip('symlinks are not available');
        return;
      }
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /link\.txt: not a regular file/);
    });

    it('catches a dot-named variant', () => {
      writeFileSync(join(dir, '.hidden.js'), TEXT);
      writeFileSync(join(dir, '.hidden.js.br'), readFileSync(join(dir, 'app.js.br')));
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /\.hidden\.js\.br: a variant must not be hidden/);
    });

    it('catches a variant of an operator-replaceable file', () => {
      writeFileSync(join(dir, 'favicon.svg'), TEXT);
      writeFileSync(join(dir, 'favicon.svg.gz'), readFileSync(join(dir, 'app.js.gz')));
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /favicon\.svg\.gz: not a variant/);
    });

    it('catches a corrupt variant', () => {
      writeFileSync(join(dir, 'app.js.gz'), 'not gzip');
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /app\.js\.gz: cannot be decompressed/);
    });

    it('fails when there are no variants at all', () => {
      for (const name of listing(dir).filter((n) => /\.(br|gz)$/.test(n))) {
        rmSync(join(dir, name));
      }
      const result = run('--check', dir);
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /no \.br or \.gz variants/);
    });

    it('does not check mtimes', () => {
      const old = new Date('2001-01-01T00:00:00Z');
      utimesSync(join(dir, 'app.js.br'), old, old);
      assert.equal(run('--check', dir).status, 0);
    });
  });
});
