/**
 * Fail when a built chunk still has a bare `elkjs` specifier (#362): the browser cannot resolve
 * it, so every Mermaid flowchart and ER diagram would stay a code block. The build runs this
 * after `ng build`. Usage: `node scripts/check-no-bare-elkjs.mjs [dir]` (default `dist/web/browser`).
 */
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

const dir = process.argv[2] ?? 'dist/web/browser';
const bad = readdirSync(dir).filter(
  (f) => f.endsWith('.js') && /["'`]elkjs[/"'`]/.test(readFileSync(join(dir, f), 'utf8')),
);
if (bad.length > 0) {
  console.error(`Bare "elkjs" specifier in: ${bad.join(', ')} (see pnpm-workspace.yaml)`);
  process.exit(1);
}
