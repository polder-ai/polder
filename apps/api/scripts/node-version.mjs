/**
 * Node.js version check for the API test script.
 *
 * The NestJS 12 packages are ESM-only and the Jest specs load them through `require(esm)`, which
 * needs Node.js 24.9 or newer. On an older Node, Jest fails with a confusing "Must use import to
 * load ES Module" error. This module holds the pure check so `check-node.mjs` can stop at once with
 * one clear line instead. It has no side effects, no imports, and no network use.
 */

/** Oldest Node.js release that can run the API tests. */
export const MIN_NODE = { major: 24, minor: 9 };

/**
 * Parse a version string such as `22.22.3` or `v22.22.3` into numbers.
 *
 * @param {unknown} version
 * @returns {{ major: number, minor: number } | null} `null` when the string is not a version.
 */
function parseVersion(version) {
  const match = /^v?(\d+)\.(\d+)(?:\.\d+)?/.exec(String(version ?? '').trim());
  if (!match) {
    return null;
  }
  return { major: Number(match[1]), minor: Number(match[2]) };
}

/**
 * Check a Node.js version against {@link MIN_NODE}.
 *
 * @param {string} current Version of the running Node.js, for example `process.versions.node`.
 *   A leading `v` is tolerated. An empty or unparsable value counts as too old.
 * @param {string | null | undefined} recommendedMajor Major version from `.node-version`, shown
 *   in the message when present.
 * @returns {string | null} `null` when `current` is new enough, otherwise the message to print.
 */
export function nodeVersionProblem(current, recommendedMajor) {
  const parsed = parseVersion(current);
  if (
    parsed &&
    (parsed.major > MIN_NODE.major ||
      (parsed.major === MIN_NODE.major && parsed.minor >= MIN_NODE.minor))
  ) {
    return null;
  }
  const found = String(current ?? '').trim() || 'unknown';
  const major = String(recommendedMajor ?? '').trim();
  const hint = major ? ` (Node.js ${major})` : '';
  return (
    `Node.js ${found} cannot run the API tests: they need Node.js ` +
    `${MIN_NODE.major}.${MIN_NODE.minor} or newer. Use the version in .node-version${hint}.`
  );
}
