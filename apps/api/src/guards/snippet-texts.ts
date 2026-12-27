/** Where a snippet holds text that a guard has to see (#284). */

import type { Snippet, SnippetImage } from '@polder-ai/shared-types';

/** Metadata that names a record. Notes, purges and the web app look it up, so it never changes. */
const IDENTITY_KEYS: ReadonlySet<string> = new Set([
  'projectId',
  'documentId',
  'uploadId',
  'page_id',
  'space_key',
  'issue_key',
]);

/** Every text of a snippet the model or the reader can get, without its links. */
export function snippetTexts(snippet: Snippet): string[] {
  const texts = [snippet.title, snippet.text];
  for (const [key, value] of Object.entries(snippet.metadata)) {
    if (typeof value === 'string' && !IDENTITY_KEYS.has(key)) texts.push(value);
  }
  for (const image of snippet.images ?? []) {
    if (image.fileName) texts.push(image.fileName);
    if (image.caption) texts.push(image.caption);
  }
  return texts;
}

/**
 * `snippet` with `text` applied to its title, text, metadata, and image names and captions, and
 * `link` to its links (the model gets `url` too). Its ids and media addresses stay. The snippet
 * that was passed is never changed; it comes back itself when nothing differs.
 */
export function mapSnippetTexts(
  snippet: Snippet,
  text: (value: string) => string,
  link: (url: string) => string,
): Snippet {
  let changed = false;
  const apply = (map: (value: string) => string, value: string): string => {
    const mapped = map(value);
    if (mapped !== value) changed = true;
    return mapped;
  };
  const metadata = Object.fromEntries(
    Object.entries(snippet.metadata).map(([key, value]) => [
      key,
      typeof value === 'string' && !IDENTITY_KEYS.has(key) ? apply(text, value) : value,
    ]),
  );
  const image = (img: SnippetImage): SnippetImage => ({
    ...img,
    ...(img.fileName ? { fileName: apply(text, img.fileName) } : {}),
    ...(img.caption ? { caption: apply(text, img.caption) } : {}),
    ...(img.sourceUrl ? { sourceUrl: apply(link, img.sourceUrl) } : {}),
  });
  const out: Snippet = {
    ...snippet,
    title: apply(text, snippet.title),
    url: apply(link, snippet.url),
    text: apply(text, snippet.text),
    metadata,
    ...(snippet.images ? { images: snippet.images.map(image) } : {}),
  };
  return changed ? out : snippet;
}
