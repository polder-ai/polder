/**
 * Stop the API test script at once when the running Node.js is too old.
 *
 * Usage (from the `test` script in `apps/api/package.json`): `node scripts/check-node.mjs`
 *
 * Prints one line to stderr and sets exit code 1 when Node.js is older than 24.9; prints nothing
 * and exits 0 otherwise. The recommended major comes from the repo-root `.node-version`; when that
 * file is missing or unreadable the message simply omits it. No network, `node:` built-ins only.
 * The syntax stays plain so that any Node.js from 14 on can still parse and run this file.
 */

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { nodeVersionProblem } from './node-version.mjs';

/** Leading major digits of `.node-version` (`26`, `v26`, `26.14.0`), or `undefined`. */
function recommendedMajor() {
  try {
    const path = fileURLToPath(new URL('../../../.node-version', import.meta.url));
    const match = /^v?(\d+)/.exec(readFileSync(path, 'utf8').trim());
    return match ? match[1] : undefined;
  } catch {
    return undefined;
  }
}

const message = nodeVersionProblem(process.versions.node, recommendedMajor());
if (message) {
  console.error(message);
  process.exitCode = 1;
}
