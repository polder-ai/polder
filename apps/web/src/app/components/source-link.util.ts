/**
 * Href-builder for filesystem source links.
 *
 * The filesystem agent emits `file:///X:/...` URIs for files on a Windows
 * drive. Browsers ignore a `file:` link from an https page, while some
 * managed desktops do open the bare drive-path form (`X:/share/plan.pdf`).
 * So for filesystem snippets the href is built from `metadata.path`,
 * converted to forward slashes and without the file:// prefix.
 *
 * Only plain drive paths (a drive letter, a colon and a backslash) are
 * converted. UNC paths (two leading backslashes) would turn into a
 * protocol-relative URL (`//server/...`) and silently resolve against https;
 * for those, and anything unrecognised, the agent-provided url is used.
 */

import type { MediaVariantWidth, Snippet } from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';

const DRIVE_PATH_RE = /^[A-Za-z]:\\/;

/**
 * A document the user added: a project's, one of the files of this chat
 * (`conversation`, #413, stored in the chat's own project), or a file of an
 * incognito chat (`incognito`, #252). No link to the original and no images in
 * beta.1; its id (metadata.documentId) names it.
 */
export function isOwnDocument(s: Pick<Snippet, 'source'>): boolean {
  return s.source === 'project' || s.source === 'conversation' || s.source === 'incognito';
}

export function filesystemHref(path: string, fallbackUrl: string): string {
  if (DRIVE_PATH_RE.test(path)) {
    return path.replace(/\\/g, '/');
  }
  return fallbackUrl;
}

/**
 * Href that opens the source of a snippet; '' for none. A path the gateway changed
 * (`documentKey`) leads nowhere, so only the url the gateway left counts then.
 */
export function snippetHref(s: Snippet): string {
  if (isOwnDocument(s)) {
    // No link to the original in beta.1; never an empty or local href.
    return '';
  }
  if (s.source === 'filesystem' && !s.documentKey) {
    return filesystemHref((s.metadata?.['path'] as string) ?? '', s.url);
  }
  return s.url;
}

/**
 * Resolves a `SnippetImage.url` — a path relative to the API origin, e.g.
 * `/api/media/confluence/{id}` — against that origin, the same way
 * `ApiService` builds every other request URL (`${environment.apiBaseUrl}${path}`).
 * This keeps thumbnails and the lightbox working behind the LAN HTTPS origin
 * instead of hardcoding localhost. Already-absolute URLs pass through
 * unchanged (defensive — the agents/gateway are only expected to emit
 * relative paths).
 */
export function resolveMediaUrl(url: string): string {
  if (/^https?:\/\//i.test(url)) {
    return url;
  }
  return `${environment.apiBaseUrl}${url}`;
}

/**
 * Thumbnail variant of a `SnippetImage.url`: the same media, downscaled by the
 * owning agent to `width` pixels.
 *
 * The tiles in the sources list, the citation panel and the image strip are
 * ~96 px tall, so fetching the original means pushing several MB across the
 * LAN to paint one of them — with four sources holding four images each, that
 * is the difference between a few hundred KB and tens of MB per answer.
 *
 * The agent falls back to the original for anything it cannot or need not
 * downscale (svg, animated gif, a source already smaller), so this is always
 * safe to ask for. The lightbox deliberately does NOT use it: there, detail is
 * the point.
 */
export function resolveMediaThumbUrl(url: string, width: MediaVariantWidth = 256): string {
  const resolved = resolveMediaUrl(url);
  return `${resolved}${resolved.includes('?') ? '&' : '?'}w=${width}`;
}

/**
 * `srcset` for a thumbnail: the 1x width plus its 2x variant, so a high-DPI
 * screen gets a sharp tile without every screen paying for those bytes.
 */
export function mediaThumbSrcset(url: string): string {
  return `${resolveMediaThumbUrl(url, 256)} 1x, ${resolveMediaThumbUrl(url, 512)} 2x`;
}
