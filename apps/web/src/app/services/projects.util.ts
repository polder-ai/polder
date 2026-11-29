/**
 * Helpers of the projects pages: the client-side upload checks against the
 * limits the gateway publishes (`capabilities.projects`), the texts for a
 * document's status and failure code, and file sizes. The gateway checks
 * everything again; these only spare the user a round trip.
 */

import { HttpErrorResponse } from '@angular/common/http';
import {
  PROJECT_DEFAULT_MAX_FILE_SIZE_MB,
  PROJECT_DOCUMENT_EXTENSIONS,
  PROJECT_DOCUMENT_PENDING_STATUSES,
  type ProjectDocument,
  type ProjectDocumentErrorCode,
  type ProjectDocumentStatus,
  type ProjectsCapability,
  isProjectDocumentErrorCode,
  isProjectDocumentStatus,
} from '@polder-ai/shared-types';

import { bodyCode, errorText } from '../i18n/error-texts';
import { type I18nText, i18nText } from '../i18n/i18n-text';

const BYTES_PER_MB = 1024 * 1024;

/** The limits to check against: the capabilities', else the contract's defaults. */
export interface UploadLimits {
  maxFileSizeMb: number;
  allowedExtensions: readonly string[];
}

export function uploadLimits(capability: ProjectsCapability | undefined): UploadLimits {
  return {
    maxFileSizeMb: capability?.maxFileSizeMb ?? PROJECT_DEFAULT_MAX_FILE_SIZE_MB,
    allowedExtensions: capability?.allowedExtensions ?? PROJECT_DOCUMENT_EXTENSIONS,
  };
}

/** The lowercase extension of a file name, without the dot; '' when there is none. */
export function fileExtension(name: string): string {
  const dot = name.lastIndexOf('.');
  return dot <= 0 || dot === name.length - 1 ? '' : name.slice(dot + 1).toLowerCase();
}

/** Value of the file input's `accept` attribute for the allowed extensions. */
export function acceptAttribute(extensions: readonly string[]): string {
  return extensions.map((e) => `.${e}`).join(',');
}

/** Why `file` cannot be uploaded (type, empty, size), or null when it can. */
export function checkProjectFile(file: File, limits: UploadLimits): I18nText | null {
  if (!limits.allowedExtensions.includes(fileExtension(file.name))) {
    return i18nText('projects.detail.upload.typeNotAllowed', {
      types: limits.allowedExtensions.join(', '),
    });
  }
  if (file.size === 0) {
    return i18nText('projects.detail.upload.empty');
  }
  if (file.size > limits.maxFileSizeMb * BYTES_PER_MB) {
    return i18nText('projects.detail.upload.tooLarge', { maxMb: limits.maxFileSizeMb });
  }
  return null;
}

/**
 * The text for a failed projects call. Like `errorText`, except that a 413
 * without a code (multer's own, for an upload above the size cap) is a file
 * that is too large for a project, not for the document tools.
 */
export function projectErrorText(err: unknown): I18nText {
  if (err instanceof HttpErrorResponse && err.status === 413 && bodyCode(err.error) === null) {
    return i18nText('errors.api.project_file_too_large');
  }
  return errorText(err);
}

/** A size for people: bytes, KB, MB or GB with one decimal from MB up. Units are not translated. */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) {
    return `${bytes} B`;
  }
  if (bytes < BYTES_PER_MB) {
    return `${Math.round(bytes / 1024)} KB`;
  }
  if (bytes < 1024 * BYTES_PER_MB) {
    return `${(bytes / BYTES_PER_MB).toFixed(1)} MB`;
  }
  return `${(bytes / (1024 * BYTES_PER_MB)).toFixed(1)} GB`;
}

/** True while the document still changes by itself, so the page keeps polling. */
export function isPendingStatus(status: ProjectDocumentStatus): boolean {
  return (PROJECT_DOCUMENT_PENDING_STATUSES as readonly string[]).includes(status);
}

export function hasPendingDocuments(documents: readonly ProjectDocument[]): boolean {
  return documents.some((d) => isPendingStatus(d.status));
}

/** Text of a document's status; a status this app does not know reads as failed. */
export function statusText(status: ProjectDocumentStatus): I18nText {
  return i18nText(`projects.status.${isProjectDocumentStatus(status) ? status : 'failed'}`);
}

/** Why a document failed; null for a document that did not fail. */
export function documentErrorText(doc: ProjectDocument): I18nText | null {
  if (doc.status !== 'failed') {
    return null;
  }
  const code: ProjectDocumentErrorCode | null = doc.errorCode;
  return isProjectDocumentErrorCode(code)
    ? i18nText(`projects.document.error.${code}`)
    : i18nText('errors.unknown');
}
