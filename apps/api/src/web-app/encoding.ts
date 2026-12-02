/**
 * Content negotiation for the precompressed web app files.
 *
 * The web build writes a Brotli (`<file>.br`) and a gzip (`<file>.gz`) copy next to each text
 * file; the gateway only picks one, it compresses nothing itself. This module holds the pure
 * rules for that choice, so they can be tested without a server:
 *
 *   - preferredCodings: which of the two codings the client accepts, best first. The rules are
 *     those of RFC 9110 section 12.5.3, with the gateway's preference (Brotli) breaking ties.
 *     `req.acceptsEncodings` is not used: it breaks ties by the client's order, so a browser that
 *     sends `gzip, deflate, br` would get the larger gzip copy.
 *   - isVariantRequest: a request that names a variant file itself. Those are never served
 *     directly; a variant is only sent as the encoded form of its original.
 *   - resolveInRoot: the absolute path of a request inside the web root, or null when the path
 *     is anything but plain segments below the root.
 */

import { isAbsolute, join, relative, sep } from 'node:path';

/** The content codings the build precompresses. */
export type ContentCoding = 'br' | 'gzip';

/** The file name suffix of each coding's variant. */
export const CODING_SUFFIX: Readonly<Record<ContentCoding, string>> = {
  br: '.br',
  gzip: '.gz',
};

/**
 * The extensions that have precompressed variants, with the Content-Type the gateway sends for
 * them. A variant is sent under its original's type, so these are the exact values `send` gives
 * the originals (web-app.spec.ts asserts that they stay equal).
 */
export const PRECOMPRESSED_TYPES: Readonly<Record<string, string>> = {
  '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
};

/** The tie-break order: Brotli is smaller, so it wins between equal weights. */
const CODINGS: readonly ContentCoding[] = ['br', 'gzip'];

/** A qvalue: 0 or 1 with at most three decimals (RFC 9110 section 12.4.2). */
const QVALUE = /^(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)$/;

/** The weight of each listed coding, lowercased; `x-gzip` counts as gzip. Malformed entries are dropped. */
function parseAcceptEncoding(header: string): Map<string, number> {
  const weights = new Map<string, number>();
  for (const entry of header.split(',')) {
    const [rawToken, ...params] = entry.split(';');
    let token = rawToken.trim().toLowerCase();
    if (token === '') continue;
    if (token === 'x-gzip') token = 'gzip';
    let q = 1;
    let valid = true;
    for (const param of params) {
      const eq = param.indexOf('=');
      const name = (eq === -1 ? param : param.slice(0, eq)).trim().toLowerCase();
      if (name !== 'q') continue;
      const value = eq === -1 ? '' : param.slice(eq + 1).trim();
      if (!QVALUE.test(value)) {
        valid = false;
        break;
      }
      q = Number(value);
    }
    // The first entry for a coding counts; a repeat does not override it.
    if (valid && !weights.has(token)) weights.set(token, q);
  }
  return weights;
}

/**
 * The codings of `acceptEncoding` the gateway can send, best first: weight above zero, highest
 * weight first, Brotli before gzip on a tie. Empty when the client asks for none of them (or
 * sends no header), which means the original file. A coding the client weighs below `identity`
 * (listed itself or through `*`) is left out. The original stays the final fallback, even for
 * `identity;q=0`: the gateway never answers 406.
 */
export function preferredCodings(acceptEncoding: string | undefined): ContentCoding[] {
  if (acceptEncoding === undefined || acceptEncoding.trim() === '') return [];
  const weights = parseAcceptEncoding(acceptEncoding);
  const star = weights.get('*');
  const identity = weights.get('identity') ?? star;
  const weighted = CODINGS.map((coding) => ({
    coding,
    q: weights.get(coding) ?? star ?? 0,
  })).filter(({ q }) => q > 0 && (identity === undefined || q >= identity));
  // Array.prototype.sort is stable, so equal weights keep the CODINGS order.
  weighted.sort((a, b) => b.q - a.q);
  return weighted.map(({ coding }) => coding);
}

/** Characters Windows drops from the end of a file name. */
const WINDOWS_TRAILING = new Set(['.', ' ', '\\']);

/**
 * True when `pathname` names a variant file (`.br`, `.gz`) rather than an original. The last
 * segment is compared the way Windows resolves a name: case-insensitive, trailing dots, spaces
 * and backslashes ignored. A last segment with both a colon and a dot (an NTFS alternate data
 * stream such as `x.js.br::$DATA`) counts as a variant request too; a dotless one such as
 * `/threads/a:b` is a client-side route. Linear in the length of the path: it runs on every
 * request before any limit applies.
 */
export function isVariantRequest(pathname: string): boolean {
  const last = pathname.slice(pathname.lastIndexOf('/') + 1).toLowerCase();
  let end = last.length;
  while (end > 0 && WINDOWS_TRAILING.has(last[end - 1])) end--;
  const name = last.slice(0, end);
  if (name.endsWith('.br') || name.endsWith('.gz')) return true;
  return last.includes(':') && last.includes('.');
}

/**
 * The absolute path of `pathname` (a decoded request path) under `root`, or null when the path
 * has a NUL, a backslash, a colon, a segment that starts with a dot (`..` included), or would
 * resolve outside `root`. Null means "do not look for a variant", not "refuse the request".
 */
export function resolveInRoot(root: string, pathname: string): string | null {
  if (/[\0\\:]/.test(pathname)) return null;
  const segments = pathname.split('/').filter((segment) => segment !== '');
  if (segments.some((segment) => segment.startsWith('.'))) return null;
  const abs = join(root, ...segments);
  const rel = relative(root, abs);
  // The root itself is a directory, not a file; `..` first or an absolute path is outside it.
  if (rel === '' || rel.split(sep)[0] === '..' || isAbsolute(rel)) return null;
  return abs;
}
