/**
 * Names in projects (ADR 0017): the rules for a project's name and for a document's display
 * name and extension, as shared-types states them. Neither name is ever logged, and neither
 * becomes part of a path: the agent stores a document as `files/<id>.<extension>`.
 */

import {
  PROJECT_DOCUMENT_NAME_MAX_LENGTH,
  PROJECT_NAME_MAX_LENGTH,
  PROJECT_NAME_PATTERN,
  type ProjectDocumentExtension,
  isProjectDocumentExtension,
} from '@polder-ai/shared-types';

/** The characters of `text`, by code point (a surrogate pair counts once). */
function chars(text: string): string[] {
  return Array.from(text);
}

/**
 * The project name to store for `raw`: NFC-normalized and trimmed, 1…PROJECT_NAME_MAX_LENGTH
 * characters, matching PROJECT_NAME_PATTERN. Null when `raw` breaks a rule.
 */
export function normalizeProjectName(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const name = raw.normalize('NFC').trim();
  const length = chars(name).length;
  if (length === 0 || length > PROJECT_NAME_MAX_LENGTH) return null;
  return PROJECT_NAME_PATTERN.test(name) ? name : null;
}

/** The base name of an uploaded file's name: what follows its last `/` or `\`, trimmed. */
function baseName(fileName: string): string {
  const parts = fileName.split(/[\\/]/);
  return (parts[parts.length - 1] ?? '').trim();
}

/**
 * The lowercase extension of an uploaded file's name when it is one of
 * PROJECT_DOCUMENT_EXTENSIONS, else null (no dot, or an unknown type).
 */
export function projectDocumentExtension(fileName: string): ProjectDocumentExtension | null {
  const base = baseName(fileName);
  const dot = base.lastIndexOf('.');
  if (dot < 0) return null;
  const ext = base.slice(dot + 1).toLowerCase();
  return isProjectDocumentExtension(ext) ? ext : null;
}

/**
 * The display name of an uploaded file: its base name, NFC-normalized, without the characters
 * PROJECT_NAME_PATTERN forbids (control characters, bidirectional overrides and isolates), cut
 * to PROJECT_DOCUMENT_NAME_MAX_LENGTH characters. `document.<ext>` when nothing is left.
 */
export function projectDocumentDisplayName(
  fileName: string,
  extension: ProjectDocumentExtension,
): string {
  const kept = chars(baseName(fileName).normalize('NFC'))
    .filter((c) => PROJECT_NAME_PATTERN.test(c))
    .join('')
    .trim();
  const cut = chars(kept).slice(0, PROJECT_DOCUMENT_NAME_MAX_LENGTH).join('').trim();
  return cut.length > 0 ? cut : `document.${extension}`;
}
