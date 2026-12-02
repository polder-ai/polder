#!/usr/bin/env node
/**
 * Print the sizes of the web app's production bundle as a Markdown table (#190).
 *
 * Reads `browser-stats.json` (written by the production build, `"statsJson": true` in
 * `apps/web/angular.json`) and the `.js` and `.css` files in `browser/` next to it. The initial
 * load is the output whose entry point is `src/main.ts`, every chunk it imports statically
 * (transitively), and the global styles; everything else is lazy. A chunk is named after its
 * entry file (`chat.routes.ts` becomes `chat-routes`), or `-` when it has none. Stats keys and
 * files match by their POSIX basename, so a Windows path separator does not matter.
 *
 * Sizes use 1 kB = 1000 bytes, like Angular's budgets. The brotli column is Angular's "estimated
 * transfer size": Node's brotli at its default quality, with files under 1024 bytes reported raw.
 * The table goes to stdout and, when GITHUB_STEP_SUMMARY is set, to the job summary. A `bundle`
 * budget whose name matches no chunk prints a `::warning::`, because Angular ignores it silently.
 *
 *     node tools/web-bundle-sizes.mjs [apps/web/dist/web] [--angular-json apps/web/angular.json]
 *
 * Exit code 1 when the stats file or the initial entry point is missing. Built-in modules only;
 * no network.
 */
import { appendFileSync, existsSync, readFileSync, readdirSync } from 'node:fs';
import { basename, dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { brotliCompressSync } from 'node:zlib';

const KB = 1000;
/** Angular reports files below this size as they are, without compressing them. */
const MIN_COMPRESSED_BYTES = 1024;
const INITIAL_ENTRY = 'src/main.ts';
const GLOBAL_STYLES_PREFIX = 'angular:styles/global';
const STATS_FILE = 'browser-stats.json';
const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));
const DEFAULT_DIST = resolve(SCRIPT_DIR, '..', 'apps', 'web', 'dist', 'web');
const DEFAULT_ANGULAR_JSON = resolve(SCRIPT_DIR, '..', 'apps', 'web', 'angular.json');

/** The last path segment, whichever separator the stats file used. */
const posixBase = (path) => path.replaceAll('\\', '/').split('/').pop() ?? path;

/** `src/app/pages/chat/chat.routes.ts` becomes `chat-routes`; no entry point becomes `-`. */
function chunkName(entryPoint) {
  if (!entryPoint) return '-';
  const last = entryPoint.replaceAll('\\', '/').split(/[/:]/).pop() ?? '';
  const stem = last.replace(/\.(?:[cm]?[jt]s|css)$/, '');
  return stem ? stem.replaceAll('.', '-') : '-';
}

const kb = (bytes) => (bytes / KB).toFixed(1);

function parseArgs(argv) {
  let dist = DEFAULT_DIST;
  let angularJson = DEFAULT_ANGULAR_JSON;
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--angular-json') {
      angularJson = resolve(argv[(i += 1)] ?? '');
    } else {
      dist = resolve(argv[i]);
    }
  }
  return { dist, angularJson };
}

/** The files of `browser/` that the stats file lists, keyed by basename. */
function listFiles(browserDir, outputs) {
  const stats = new Map();
  for (const [key, output] of Object.entries(outputs)) stats.set(posixBase(key), output);
  const files = [];
  for (const entry of readdirSync(browserDir, { recursive: true })) {
    const name = posixBase(String(entry));
    if (!/\.(?:js|css)$/.test(name) || !stats.has(name)) continue;
    files.push({ name, path: join(browserDir, String(entry)), output: stats.get(name) });
  }
  return files;
}

/** Files reachable from `main` through static imports; dynamic imports start lazy chunks. */
function initialClosure(files) {
  const byName = new Map(files.map((file) => [file.name, file]));
  const main = files.find(
    (file) => file.output.entryPoint?.replaceAll('\\', '/') === INITIAL_ENTRY,
  );
  if (!main) return null;
  const initial = new Set();
  const queue = [main];
  while (queue.length > 0) {
    const file = queue.pop();
    if (initial.has(file.name)) continue;
    initial.add(file.name);
    for (const imported of file.output.imports ?? []) {
      if (imported.kind !== 'import-statement') continue;
      const next = byName.get(posixBase(imported.path));
      if (next) queue.push(next);
    }
  }
  for (const file of files) {
    if (file.output.entryPoint?.startsWith(GLOBAL_STYLES_PREFIX)) initial.add(file.name);
  }
  return initial;
}

function measure(file) {
  const content = readFileSync(file.path);
  const raw = content.length;
  const brotli = raw < MIN_COMPRESSED_BYTES ? raw : brotliCompressSync(content).length;
  return { raw, brotli };
}

function productionBudgets(angularJsonPath) {
  if (!existsSync(angularJsonPath)) return [];
  const config = JSON.parse(readFileSync(angularJsonPath, 'utf8'));
  const production = config.projects?.web?.architect?.build?.configurations?.production;
  return production?.budgets ?? [];
}

function describeBudget(budget) {
  const label = budget.name ? `${budget.type} \`${budget.name}\`` : budget.type;
  const limits = [];
  if (budget.maximumWarning) limits.push(`warning ${budget.maximumWarning}`);
  if (budget.maximumError) limits.push(`error ${budget.maximumError}`);
  return `${label} (${limits.join(', ')})`;
}

function main() {
  const { dist, angularJson } = parseArgs(process.argv.slice(2));
  const statsPath = join(dist, STATS_FILE);
  if (!existsSync(statsPath)) {
    console.error(`${statsPath} not found: build with "statsJson": true first.`);
    return 1;
  }
  const stats = JSON.parse(readFileSync(statsPath, 'utf8'));
  const files = listFiles(join(dist, 'browser'), stats.outputs ?? {});
  const initial = initialClosure(files);
  if (!initial) {
    console.error(`${statsPath} has no output for ${INITIAL_ENTRY}.`);
    return 1;
  }

  const rows = files.map((file) => ({
    name: file.name,
    isInitial: initial.has(file.name),
    chunk: chunkName(file.output.entryPoint),
    ...measure(file),
  }));
  rows.sort((a, b) => Number(b.isInitial) - Number(a.isInitial) || b.raw - a.raw);

  const total = rows
    .filter((row) => row.isInitial)
    .reduce((sum, row) => ({ raw: sum.raw + row.raw, brotli: sum.brotli + row.brotli }), {
      raw: 0,
      brotli: 0,
    });
  const budgets = productionBudgets(angularJson);
  const chunkNames = new Set(rows.map((row) => row.chunk));

  const lines = [
    '## Web bundle sizes',
    '',
    '| File | Kind | Name | Raw (kB) | Brotli (kB) |',
    '| --- | --- | --- | ---: | ---: |',
    ...rows.map(
      (row) =>
        `| ${row.name} | ${row.isInitial ? 'initial' : 'lazy'} | ${row.chunk} | ${kb(row.raw)} | ${kb(row.brotli)} |`,
    ),
    `| **Initial total** | | | **${kb(total.raw)}** | **${kb(total.brotli)}** |`,
    '',
    '1 kB = 1000 bytes. Brotli is the estimated transfer size at default quality; files under 1024 bytes are raw.',
  ];
  if (budgets.length > 0) {
    lines.push('', `Budgets (production): ${budgets.map(describeBudget).join('; ')}.`);
  }
  const markdown = `${lines.join('\n')}\n`;

  console.log(markdown);
  for (const budget of budgets) {
    if (budget.type === 'bundle' && budget.name && !chunkNames.has(budget.name)) {
      console.log(`::warning::Bundle budget "${budget.name}" matches no chunk in ${statsPath}.`);
    }
  }
  if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, markdown);
  return 0;
}

process.exitCode = main();
