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
 */

import { existsSync, statSync } from 'node:fs';
import { join } from 'node:path';

import type { NextFunction, Request, Response } from 'express';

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

/** The request handler that serves the build in `root` (an absolute directory). */
export function createWebAppHandler(root: string): WebAppHandler {
  const send = (
    res: Response,
    relPath: string,
    cacheControl: string,
    onMissing: () => void,
    next: NextFunction,
  ): void => {
    res.sendFile(
      relPath,
      {
        root,
        dotfiles: 'ignore',
        cacheControl: false,
        headers: { ...WEB_APP_SECURITY_HEADERS, 'Cache-Control': cacheControl },
      },
      (err?: Error & { status?: number; code?: string }) => {
        if (!err) return;
        // A client that went away mid-transfer: nothing left to answer.
        if (res.headersSent) return;
        if (isMissing(err)) return onMissing();
        // Anything else (a path that climbs out of the root, a malformed name): not ours.
        next();
      },
    );
  };

  return (req, res, next) => {
    if (req.method !== 'GET' && req.method !== 'HEAD') return next();
    const pathname = requestPath(req);
    if (pathname === null || isGatewayPath(pathname)) return next();

    const fallback = (): void => {
      if (!isAppRoute(req, pathname)) return next();
      send(res, INDEX, REVALIDATE, next, next);
    };

    if (pathname.endsWith('/')) return fallback();
    const cacheControl = isHashedAsset(pathname) ? IMMUTABLE : REVALIDATE;
    send(res, pathname, cacheControl, fallback, next);
  };
}
