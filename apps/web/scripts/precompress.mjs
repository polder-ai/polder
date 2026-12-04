/**
 * Precompress the built web app.
 *
 * Writes a Brotli (`.br`) and a gzip (`.gz`) variant next to every text asset in the build output,
 * so the API gateway can serve them without compressing on each request. The output is
 * deterministic: variants of an earlier run are deleted first, files are visited in sorted order,
 * the compressor settings are fixed, and the gzip header carries no timestamp and a fixed OS byte.
 *
 * Usage:
 *   node scripts/precompress.mjs                 compress ../dist/web/browser
 *   node scripts/precompress.mjs --dir <path>    compress another production build output
 *   node scripts/precompress.mjs --check <dir>   verify every variant against its original
 *
 * Each variant gets the modification time of its original: the gateway treats a variant whose
 * mtime differs (in whole seconds) from the original as stale. A variant is kept only when it is at
 * most 90% of the original size. `images/`, `favicon.svg`, and `branding.json` get no variants:
 * operators replace them. A directory is only compressed when it looks like a production build
 * (`index.html` plus a hashed `main-*.js`), because the script deletes files there.
 *
 * `--check` is strict: no symlink or other non-regular entry, no variant without an original, no
 * variant that differs from a fresh compression of its original, and at least one variant. It
 * does not compare modification times. Plain Node, `node:` built-ins only.
 */

import {
  constants,
  brotliCompressSync,
  brotliDecompressSync,
  gunzipSync,
  gzipSync,
} from 'node:zlib';
import {
  existsSync,
  lstatSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  utimesSync,
  writeFileSync,
} from 'node:fs';
import { join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

/** Extensions that get variants (compared case-insensitively). */
const COMPRESSIBLE = ['.js', '.css', '.html', '.json', '.svg'];
/** Smaller files are not worth a variant. */
const MIN_SIZE = 1024;
/** A variant is kept only when `variantSize <= original * MAX_RATIO_PERCENT / 100`. */
const MAX_RATIO_PERCENT = 90;
const BROTLI_QUALITY = 11;
const GZIP_LEVEL = 9;
/** Offset of the OS byte in the gzip header; fixed so the output is identical across platforms. */
const GZIP_OS_BYTE = 9;
const GZIP_OS_UNKNOWN = 0xff;

const DEFAULT_DIR = fileURLToPath(new URL('../dist/web/browser/', import.meta.url));
const USAGE = 'usage: precompress.mjs [--dir <path>] | precompress.mjs --check <dir>';
/** Marker of a production build next to `index.html`: the hashed main bundle. */
const BUILD_MARKER = /^main-[A-Za-z0-9_-]+\.js$/;
/** Operator-replaceable files (paths relative to the web root, lower case): never compressed. */
const EXCLUDED_FILES = ['favicon.svg', 'branding.json'];
const EXCLUDED_DIRS = ['images/'];

/** Variant files: an allowed extension followed by `.br` or `.gz`. */
const VARIANT_PATTERN = /\.(js|css|html|json|svg)\.(br|gz)$/i;

/** Extension of `name` in lower case, or an empty string. */
function extensionOf(name) {
  const dot = name.lastIndexOf('.');
  return dot < 0 ? '' : name.slice(dot).toLowerCase();
}

/**
 * Parse the command line.
 * Rejects anything unknown, positional directories included: pnpm appends extra arguments to the
 * last command of a script, and this script deletes files.
 */
function parseArgs(argv) {
  let check = null;
  let dir = null;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--check' || arg === '--dir') {
      const value = argv[i + 1];
      if (value === undefined || value.startsWith('-')) {
        throw new Error(`${arg} needs a directory. ${USAGE}`);
      }
      if (arg === '--check' ? check !== null : dir !== null) {
        throw new Error(`${arg} given twice. ${USAGE}`);
      }
      if (arg === '--check') check = value;
      else dir = value;
      i += 1;
    } else {
      throw new Error(`unknown argument: ${arg}. ${USAGE}`);
    }
  }
  if (check !== null && dir !== null) {
    throw new Error(`--check and --dir cannot be combined. ${USAGE}`);
  }
  if (check !== null) return { check: true, dir: resolve(check) };
  return { check: false, dir: resolve(dir ?? DEFAULT_DIR) };
}

/** Sort by plain `<` comparison, independent of the locale. */
function byName(a, b) {
  return a.name < b.name ? -1 : a.name > b.name ? 1 : 0;
}

/** Regular files below `dir`, sorted by name, without symlinks and dotfiles. */
function walk(dir) {
  const files = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })
    .filter((e) => !e.name.startsWith('.') && !e.isSymbolicLink())
    .sort(byName)) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...walk(path));
    } else if (entry.isFile()) {
      files.push(path);
    }
  }
  return files;
}

/**
 * Every entry below `dir` for `--check`: regular files are returned, anything else (a symlink, a
 * socket, a device) is reported in `problems`. Dotfiles are included.
 */
function walkStrict(dir, problems) {
  const files = [];
  for (const entry of readdirSync(dir, { withFileTypes: true }).sort(byName)) {
    const path = join(dir, entry.name);
    if (entry.isSymbolicLink() || !(entry.isFile() || entry.isDirectory())) {
      problems.push(`${path}: not a regular file or directory`);
    } else if (entry.isDirectory()) {
      files.push(...walkStrict(path, problems));
    } else {
      files.push(path);
    }
  }
  return files;
}

/** Path of `file` relative to `dir` with `/` separators and lower case, for the rules below. */
function relKey(dir, file) {
  return relative(dir, file).split(sep).join('/').toLowerCase();
}

/** True for the operator-replaceable files that never get variants. */
function isExcluded(rel) {
  return EXCLUDED_FILES.includes(rel) || EXCLUDED_DIRS.some((prefix) => rel.startsWith(prefix));
}

/** The directory itself must be a real directory with an `index.html`. */
function requireWebRoot(dir) {
  const index = join(dir, 'index.html');
  if (!existsSync(dir) || lstatSync(dir).isSymbolicLink() || !statSync(dir).isDirectory()) {
    throw new Error(`refusing to run: ${dir} is not a real directory`);
  }
  if (!existsSync(index) || !lstatSync(index).isFile()) {
    throw new Error(`refusing to run: ${dir} has no index.html, so it is not a build output`);
  }
}

/** Refuse anything but a production build output: this mode deletes files. */
function requireBuildDir(dir) {
  requireWebRoot(dir);
  const hasMain = readdirSync(dir).some((name) => BUILD_MARKER.test(name));
  if (!hasMain) {
    throw new Error(
      `refusing to run: ${dir} has no hashed main-*.js next to index.html, ` +
        'so it is not a production build output',
    );
  }
}

/** Compress `data` with the pinned Brotli settings. */
function brotli(data) {
  return brotliCompressSync(data, {
    params: {
      [constants.BROTLI_PARAM_QUALITY]: BROTLI_QUALITY,
      [constants.BROTLI_PARAM_MODE]: constants.BROTLI_MODE_TEXT,
      [constants.BROTLI_PARAM_SIZE_HINT]: data.length,
    },
  });
}

/** Compress `data` with gzip and normalize the OS byte of the header. */
function gzip(data) {
  const out = gzipSync(data, { level: GZIP_LEVEL });
  out[GZIP_OS_BYTE] = GZIP_OS_UNKNOWN;
  return out;
}

/**
 * The modification time, in seconds, to give a variant of a file with stats `st`. Not `st.mtime`:
 * that Date rounds to the millisecond, so an original modified in the last half millisecond of a
 * second would give its variant the next second, and the gateway would treat it as stale.
 * Truncating to the millisecond keeps the variant in the original's second.
 */
function variantTime(st) {
  return Math.floor(st.mtimeMs) / 1000;
}

/** Compress every candidate below `dir`; returns the summary numbers. */
function compressDir(dir) {
  requireBuildDir(dir);
  const files = walk(dir);

  for (const file of files) {
    if (VARIANT_PATTERN.test(file)) rmSync(file, { force: true });
  }

  const totals = { files: 0, raw: 0, br: 0, gz: 0, brKept: 0, gzKept: 0 };
  for (const file of files) {
    if (VARIANT_PATTERN.test(file) || !COMPRESSIBLE.includes(extensionOf(file))) continue;
    if (isExcluded(relKey(dir, file))) continue;
    const st = statSync(file);
    if (st.size < MIN_SIZE) continue;
    const original = readFileSync(file);
    totals.files += 1;
    totals.raw += original.length;

    const variants = [
      { suffix: '.br', data: brotli(original), unpack: brotliDecompressSync, key: 'br' },
      { suffix: '.gz', data: gzip(original), unpack: gunzipSync, key: 'gz' },
    ];
    for (const { suffix, data, unpack, key } of variants) {
      if (!unpack(data).equals(original)) {
        throw new Error(`${file}${suffix} does not decompress to the original`);
      }
      if (data.length * 100 > original.length * MAX_RATIO_PERCENT) continue;
      // Never write through a symlink: remove whatever is there, then create exclusively.
      rmSync(file + suffix, { force: true });
      writeFileSync(file + suffix, data, { flag: 'wx' });
      utimesSync(file + suffix, st.atime, variantTime(st));
      totals[key] += data.length;
      totals[`${key}Kept`] += 1;
    }
  }
  return totals;
}

/**
 * Verify every variant below `dir`; returns the number of variants, or throws a list of problems.
 * A variant must decode to its original and equal a fresh compression of it byte for byte, so
 * nothing can hide behind the end of a compressed stream.
 */
function checkDir(dir) {
  requireWebRoot(dir);
  const problems = [];
  let count = 0;
  for (const file of walkStrict(dir, problems)) {
    const suffix = extensionOf(file);
    if (suffix !== '.br' && suffix !== '.gz') continue;
    count += 1;
    const rel = relKey(dir, file);
    if (rel.split('/').some((part) => part.startsWith('.'))) {
      problems.push(`${file}: a variant must not be hidden (dot-named)`);
      continue;
    }
    const originalPath = file.slice(0, -suffix.length);
    const originalRel = rel.slice(0, -suffix.length);
    if (!COMPRESSIBLE.includes(extensionOf(originalPath)) || isExcluded(originalRel)) {
      problems.push(`${file}: not a variant of a file this script compresses`);
      continue;
    }
    if (!existsSync(originalPath) || !lstatSync(originalPath).isFile()) {
      problems.push(`${file}: no original file next to it`);
      continue;
    }
    const content = readFileSync(file);
    const original = readFileSync(originalPath);
    let unpacked;
    try {
      unpacked = (suffix === '.br' ? brotliDecompressSync : gunzipSync)(content);
    } catch (error) {
      problems.push(`${file}: cannot be decompressed (${error.message})`);
      continue;
    }
    if (!unpacked.equals(original)) {
      problems.push(`${file}: does not match its original`);
    } else if (!content.equals(suffix === '.br' ? brotli(original) : gzip(original))) {
      problems.push(`${file}: is not the compression this script makes of its original`);
    }
  }
  if (count === 0) problems.push(`${dir}: no .br or .gz variants found`);
  if (problems.length > 0) throw new Error(problems.join('\n'));
  return count;
}

function main() {
  const { check, dir } = parseArgs(process.argv.slice(2));
  if (check) {
    console.log(`precompress: ${checkDir(dir)} variants verified in ${dir}`);
    return;
  }
  const t = compressDir(dir);
  console.log(
    `precompress: ${t.files} files, raw ${t.raw} bytes, ` +
      `br ${t.br} bytes (${t.brKept} files), gz ${t.gz} bytes (${t.gzKept} files)`,
  );
}

try {
  main();
} catch (error) {
  console.error(`precompress: ${error.message}`);
  process.exit(1);
}
