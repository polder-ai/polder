/**
 * The built web app, served by the gateway on its own origin (`api.webRoot`).
 *
 * One request handler, no extra dependency: Express's `res.sendFile` (the `send` module) gives
 * content types, ETag and Last-Modified revalidation, range requests, and refuses paths that
 * climb out of the root. The handler adds:
 *
 *   - Never shadowing the gateway: a path under `/api` or `/healthz` is passed on untouched,
 *     whatever is on disk.
 *   - Caching: the hashed bundles Angular emits (`main-<hash>.js`, `styles-<hash>.css`,
 *     `media/*-<hash>.woff2`) are immutable for a year; every other file, `index.html` included,
 *     is revalidated on each load (`no-cache`), so a new build shows up at once.
 *   - The SPA fallback: a GET or HEAD for a path without a file extension that accepts HTML
 *     (a deep link such as `/admin/roles`) gets `index.html`, and the Angular router takes over.
 *     Anything else that is not a file goes on to the gateway, which answers 404.
 *   - Security headers on every response it sends (see WEB_APP_SECURITY_HEADERS).
 *   - Precompressed files: the web build writes a Brotli (`.br`) and a gzip (`.gz`) copy next
 *     to each larger text file (`.js`, `.css`, `.html`, `.json`, `.svg`); the gateway compresses
 *     nothing itself. When the client accepts a coding (encoding.ts picks it, Brotli first) and
 *     the copy is there, the copy is sent with Content-Encoding, the original's Content-Type
 *     and Cache-Control, and an ETag of its own (`W/"<size>-<mtime>-br"`), so a cache never
 *     revalidates one coding against another. Every text response carries
 *     `Vary: Accept-Encoding`, the original included. The original is sent instead when the
 *     client accepts no coding, the request has a Range header (byte ranges are of the
 *     original), or the copy is missing or stale: its modification time must fall in the same
 *     second as the original's, so a build that rewrote the original without its copies fails
 *     safe. The SPA fallback's index.html is compressed the same way. A request for a copy
 *     itself (`main.js.br`) is not served: the gateway answers 404.
 *   - Only regular files are sent: a directory, a device name (`/CON`, `/COM1.js` on Windows) or
 *     a path that does not resolve plainly inside the root is "no such file". A path longer
 *     than MAX_PATH_LENGTH goes to the gateway unexamined.
 *   - A send that fails before anything went out leaves no headers behind: the next attempt,
 *     or the gateway's 404, starts clean. A failed `If-Match` (412) and an unsatisfiable range
 *     (416) are answered with their own status.
 */

import { existsSync, statSync, type Stats } from 'node:fs';
import { stat } from 'node:fs/promises';
import { extname, join } from 'node:path';

import type { NextFunction, Request, Response } from 'express';

import {
  CODING_SUFFIX,
  type ContentCoding,
  PRECOMPRESSED_TYPES,
  isVariantRequest,
  preferredCodings,
  resolveInRoot,
} from './encoding';

/**
 * Content-Security-Policy of the web app. The production build satisfies it as it is:
 *
 *   - script-src 'self': no inline script. The theme bootstrap is a file (`theme-init.js`), and
 *     the production build does not inline critical CSS, which would add an `onload` handler.
 *   - style-src 'unsafe-inline': Angular inserts component styles as <style> elements at
 *     runtime, and index.html carries the inline splash styles. Styles cannot run code.
 *   - img-src data:: images inside rendered Markdown may be data URLs. Remote images stay
 *     blocked, so an answer cannot make the browser call a third party.
 *   - connect-src 'self': the app only talks to its own origin (the gateway).
 *   - frame-ancestors 'none' with X-Frame-Options for older browsers: no framing.
 */
export const WEB_APP_CSP = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "font-src 'self'",
  "connect-src 'self'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join('; ');

/** Headers on every response of the web app handler (files and the index fallback). */
export const WEB_APP_SECURITY_HEADERS: Readonly<Record<string, string>> = {
  'Content-Security-Policy': WEB_APP_CSP,
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'no-referrer',
  'X-Frame-Options': 'DENY',
};

/**
 * Path prefixes the gateway answers itself; the web app never serves anything under them.
 * `/admin/claim` is the single-user admin claim (admin/admin.controller.ts): without it, the
 * SPA fallback would answer a browser's GET with `index.html`.
 */
export const GATEWAY_PATHS: readonly string[] = ['/api', '/healthz', '/admin/claim'];

const INDEX = 'index.html';
const IMMUTABLE = 'public, max-age=31536000, immutable';
const REVALIDATE = 'no-cache';
/** A longer decoded path is never a file of the build: it goes to the gateway unexamined. */
const MAX_PATH_LENGTH = 2048;

/** True for `/api`, `/api/...`, `/healthz`, `/admin/claim` and below: the gateway's own routes. */
export function isGatewayPath(pathname: string): boolean {
  return GATEWAY_PATHS.some((prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`));
}

/**
 * True for a file name Angular gave a content hash: a top-level `<name>-<hash>.js|css`, or any
 * file under `media/` (fonts and images referenced from CSS). Files copied from `public/` keep
 * their names and are revalidated instead.
 */
export function isHashedAsset(relPath: string): boolean {
  const parts = relPath.replace(/^\/+/, '').split('/');
  const name = parts[parts.length - 1];
  if (parts.length === 1) return /-[A-Za-z0-9]{8}\.(?:js|css)$/.test(name);
  return parts.length === 2 && parts[0] === 'media' && /-[A-Za-z0-9]{8}\.[A-Za-z0-9]+$/.test(name);
}

/** The path of the request as the browser sent it, decoded; null when it cannot be decoded. */
function requestPath(req: Request): string | null {
  // originalUrl, not path: a middleware mounted under a pattern sees a shortened req.path.
  const raw = new URL(req.originalUrl || req.url, 'http://localhost').pathname;
  try {
    return decodeURIComponent(raw);
  } catch {
    return null;
  }
}

/** True for a client-side route: no file extension in the last segment, and HTML accepted. */
function isAppRoute(req: Request, pathname: string): boolean {
  const last = pathname.slice(pathname.lastIndexOf('/') + 1);
  return !last.includes('.') && req.accepts('html') === 'html';
}

/** Errors of `sendFile` that mean "no such file here" rather than a failure. */
function isMissing(err: Error & { status?: number; code?: string }): boolean {
  return err.status === 404 || ['ENOENT', 'EISDIR', 'ENOTDIR'].includes(err.code ?? '');
}

/**
 * Why `dir` cannot be served, or null when it can. A directory without an `index.html` is no
 * web build, so serving stays off.
 */
export function webRootProblem(dir: string): string | null {
  const index = join(dir, INDEX);
  return existsSync(index) && statSync(index).isFile() ? null : `${index} does not exist`;
}

/**
 * True when the gateway serves the built web app from `webRoot` (`api.webRoot`): the rule of
 * WebAppMiddleware, for the routes that behave differently then (the admin claim's redirect,
 * the Origin allow-list of TrustedRequestGuard).
 */
export function servesWebApp(webRoot: string | undefined): boolean {
  return typeof webRoot === 'string' && webRoot !== '' && webRootProblem(webRoot) === null;
}

export type WebAppHandler = (req: Request, res: Response, next: NextFunction) => void;

/** `existing` (a response's Vary) with Accept-Encoding added; never drops what is there. */
function varyAcceptEncoding(existing: number | string | string[] | undefined): string {
  const fields = (Array.isArray(existing) ? existing.join(',') : String(existing ?? ''))
    .split(',')
    .map((field) => field.trim())
    .filter((field) => field !== '');
  const covered = fields.some(
    (field) => field === '*' || field.toLowerCase() === 'accept-encoding',
  );
  return (covered ? fields : [...fields, 'Accept-Encoding']).join(', ');
}

/** The stats of `path`, or null when it cannot be read (missing, no access, any error). */
async function statOrNull(path: string): Promise<Stats | null> {
  try {
    return await stat(path);
  } catch {
    return null;
  }
}

/** The whole second of a modification time: build tools and file systems round below that. */
function mtimeSecond(stats: Stats): number {
  return Math.floor(stats.mtimeMs / 1000);
}

/**
 * The coding of the precompressed copy of `abs` to send for `codings` (best first), or null for
 * the original (`original` holds its stats). A copy counts only when it is a regular file
 * modified in the same second as the original.
 */
async function pickVariant(
  abs: string,
  original: Stats,
  codings: readonly ContentCoding[],
): Promise<ContentCoding | null> {
  for (const coding of codings) {
    const variant = await statOrNull(abs + CODING_SUFFIX[coding]);
    if (variant?.isFile() && mtimeSecond(variant) === mtimeSecond(original)) return coding;
  }
  return null;
}

/**
 * Headers a send attempt may set before it fails. They are put back as they were before the
 * attempt, so the next attempt, or the gateway's own 404, does not carry them: a 404 with
 * `Content-Encoding: br` or a year of caching would break the client or poison its cache.
 */
const ATTEMPT_HEADERS: readonly string[] = [
  'Accept-Ranges',
  'Cache-Control',
  'Content-Encoding',
  'Content-Length',
  'Content-Range',
  'Content-Type',
  'ETag',
  'Last-Modified',
  'Vary',
  ...Object.keys(WEB_APP_SECURITY_HEADERS),
];

type HeaderSnapshot = ReadonlyMap<string, ReturnType<Response['getHeader']>>;

function snapshotHeaders(res: Response): HeaderSnapshot {
  return new Map(ATTEMPT_HEADERS.map((name) => [name, res.getHeader(name)]));
}

function restoreHeaders(res: Response, snapshot: HeaderSnapshot): void {
  for (const [name, value] of snapshot) {
    if (value === undefined) res.removeHeader(name);
    else res.setHeader(name, value);
  }
}

type SendError = Error & { status?: number; code?: string; headers?: Record<string, string> };

/**
 * Answers a failed precondition (412, `If-Match`) or an unsatisfiable range (416) with its own
 * status, the security headers, and for 416 the `Content-Range` that names the file's length.
 */
function answerStatus(res: Response, err: SendError): void {
  res.statusCode = err.status ?? 500;
  for (const [name, value] of Object.entries(WEB_APP_SECURITY_HEADERS)) res.setHeader(name, value);
  const range = err.headers?.['Content-Range'];
  if (err.status === 416 && range !== undefined) res.setHeader('Content-Range', range);
  res.setHeader('Content-Length', '0');
  res.end();
}

/** The request handler that serves the build in `root` (an absolute directory). */
export function createWebAppHandler(root: string): WebAppHandler {
  /**
   * Sends `relPath` as it is on disk with `headers`. When that fails before anything went out,
   * the headers are put back as in `snapshot` first; then a missing file calls `onMissing`, a
   * 412 or 416 is answered as such, and anything else (a path that climbs out of the root, a
   * file that cannot be opened) goes to the gateway.
   */
  const sendOriginal = (
    res: Response,
    relPath: string,
    headers: Record<string, string>,
    snapshot: HeaderSnapshot,
    onMissing: () => void,
    next: NextFunction,
  ): void => {
    res.sendFile(
      relPath,
      { root, dotfiles: 'ignore', cacheControl: false, headers },
      (err?: SendError) => {
        if (!err) return;
        // A client that went away mid-transfer: nothing left to answer.
        if (res.headersSent) return;
        restoreHeaders(res, snapshot);
        if (isMissing(err)) return onMissing();
        if (err.status === 412 || err.status === 416) return answerStatus(res, err);
        next();
      },
    );
  };

  /**
   * Serves `relPath` with `cacheControl` (chosen from the requested path), or calls `onMissing`
   * when there is no such file. Only a regular file is sent: a directory, device, FIFO or a
   * path that does not resolve plainly inside the root counts as missing. A text file goes out
   * precompressed when the client accepts a coding and a fresh copy exists; everything else
   * goes out as it is.
   */
  const serve = (
    req: Request,
    res: Response,
    relPath: string,
    cacheControl: string,
    onMissing: () => void,
    next: NextFunction,
  ): void => {
    const abs = resolveInRoot(root, relPath);
    if (abs === null) return onMissing();

    const snapshot = snapshotHeaders(res);
    const headers: Record<string, string> = {
      ...WEB_APP_SECURITY_HEADERS,
      'Cache-Control': cacheControl,
    };
    const type = PRECOMPRESSED_TYPES[extname(relPath).toLowerCase()];
    // The response depends on Accept-Encoding even when it is the original.
    if (type !== undefined) headers['Vary'] = varyAcceptEncoding(res.getHeader('Vary'));
    const original = (): void => sendOriginal(res, relPath, headers, snapshot, onMissing, next);

    const sendVariant = (coding: ContentCoding, stats: Stats, contentType: string): void => {
      const tag = `${stats.size.toString(16)}-${stats.mtime.getTime().toString(16)}`;
      res.sendFile(
        relPath + CODING_SUFFIX[coding],
        {
          root,
          dotfiles: 'ignore',
          cacheControl: false,
          acceptRanges: false,
          headers: {
            ...headers,
            'Content-Encoding': coding,
            'Content-Type': contentType,
            ETag: `W/"${tag}-${CODING_SUFFIX[coding].slice(1)}"`,
          },
        },
        (err?: SendError) => {
          if (!err || res.headersSent) return;
          // The copy failed before anything went out (gone, unreadable, a precondition on its
          // ETag): the original, without the copy's headers, gets the last word.
          restoreHeaders(res, snapshot);
          original();
        },
      );
    };

    statOrNull(abs)
      .then(async (stats) => {
        // Unreadable: send reports it as before (missing, or an error that goes to the gateway).
        if (stats === null) return original();
        if (!stats.isFile()) return onMissing();
        if (type === undefined || req.headers.range !== undefined) return original();
        const codings = preferredCodings(req.headers['accept-encoding']);
        const coding = codings.length === 0 ? null : await pickVariant(abs, stats, codings);
        if (coding === null) return original();
        sendVariant(coding, stats, type);
      })
      // The stats do not reject (an error means "the original"), so this only catches a throw
      // from sendFile, which a synchronous handler would have passed to Express.
      .catch((err: unknown) => {
        if (!res.headersSent) next(err);
      });
  };

  return (req, res, next) => {
    if (req.method !== 'GET' && req.method !== 'HEAD') return next();
    const pathname = requestPath(req);
    if (pathname === null || isGatewayPath(pathname)) return next();
    if (pathname.length > MAX_PATH_LENGTH) return next();
    // A precompressed copy is only sent as the encoded form of its original, never by name.
    if (isVariantRequest(pathname)) return next();

    const fallback = (): void => {
      if (!isAppRoute(req, pathname)) return next();
      serve(req, res, INDEX, REVALIDATE, next, next);
    };

    if (pathname.endsWith('/')) return fallback();
    const cacheControl = isHashedAsset(pathname) ? IMMUTABLE : REVALIDATE;
    serve(req, res, pathname, cacheControl, fallback, next);
  };
}
