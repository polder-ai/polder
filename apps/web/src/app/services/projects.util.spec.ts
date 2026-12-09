/**
 * Spec for the projects helpers: the client-side upload checks against the
 * published limits (type, empty, size), the file input's accept string, the
 * 413 without a code, the pending statuses that keep the page polling, and a
 * text for every document status and failure code. Texts are asserted in
 * English, the catalog the tests run with.
 */

import { HttpErrorResponse } from '@angular/common/http';
import { TestBed } from '@angular/core/testing';
import { TranslocoService } from '@jsverse/transloco';
import {
  PROJECT_DOCUMENT_ERROR_CODES,
  PROJECT_DOCUMENT_PENDING_STATUSES,
  PROJECT_DOCUMENT_STATUSES,
  type ProjectDocument,
  type ProjectsCapability,
} from '@polder-ai/shared-types';

import { translateText } from '../i18n/i18n-text.pipe';
import {
  acceptAttribute,
  checkProjectFile,
  documentErrorText,
  fileExtension,
  formatBytes,
  hasPendingDocuments,
  isPendingStatus,
  projectErrorText,
  statusText,
  uploadLimits,
} from './projects.util';

const LIMITS = uploadLimits({
  available: true,
  maxFileSizeMb: 2,
  allowedExtensions: ['pdf', 'docx', 'md'],
});

function fileOf(name: string, bytes: number): File {
  return new File([new Uint8Array(bytes)], name);
}

function doc(over: Partial<ProjectDocument> = {}): ProjectDocument {
  return {
    id: 'd-1',
    projectId: 'p-1',
    name: 'Contract.pdf',
    extension: 'pdf',
    sizeBytes: 10,
    createdAt: 0,
    status: 'ready',
    errorCode: null,
    ...over,
  };
}

describe('projects helpers', () => {
  const english = (text: Parameters<typeof translateText>[1]): string =>
    translateText(TestBed.inject(TranslocoService), text);

  it('reads the limits of the capabilities, else the contract defaults', () => {
    const capability: ProjectsCapability = {
      available: true,
      maxFileSizeMb: 5,
      allowedExtensions: ['txt'],
    };
    expect(uploadLimits(capability)).toEqual({ maxFileSizeMb: 5, allowedExtensions: ['txt'] });
    expect(uploadLimits(undefined)).toEqual({
      maxFileSizeMb: 25,
      allowedExtensions: ['pdf', 'docx', 'xlsx', 'txt', 'md', 'html', 'doc', 'xls'],
    });
  });

  it('finds the extension of a file name, lowercase and without the dot', () => {
    expect(fileExtension('Report.PDF')).toBe('pdf');
    expect(fileExtension('a.b.docx')).toBe('docx');
    expect(fileExtension('README')).toBe('');
    expect(fileExtension('.hidden')).toBe('');
    expect(fileExtension('trailing.')).toBe('');
  });

  it('builds the accept string of the file input', () => {
    expect(acceptAttribute(['pdf', 'md'])).toBe('.pdf,.md');
  });

  describe('checkProjectFile', () => {
    it('lets a file within the limits through', () => {
      expect(checkProjectFile(fileOf('plan.PDF', 1000), LIMITS)).toBeNull();
    });

    it('refuses an extension that is not allowed, naming the allowed ones', () => {
      const problem = checkProjectFile(fileOf('sheet.xlsx', 1000), LIMITS);
      expect(problem && english(problem)).toBe(
        'This file type is not allowed. Allowed types: pdf, docx, md.',
      );
      expect(checkProjectFile(fileOf('noextension', 1000), LIMITS)).not.toBeNull();
    });

    it('refuses an empty file', () => {
      const problem = checkProjectFile(fileOf('plan.pdf', 0), LIMITS);
      expect(problem && english(problem)).toBe('The file is empty.');
    });

    it('refuses a file above the size limit and accepts one exactly at it', () => {
      const problem = checkProjectFile(fileOf('plan.pdf', 2 * 1024 * 1024 + 1), LIMITS);
      // Says who can raise the limit and where (#307).
      expect(problem && english(problem)).toBe(
        'The file is too large (at most 2 MB). An administrator can change this limit under ' +
          'Administration → Settings.',
      );
      expect(checkProjectFile(fileOf('plan.pdf', 2 * 1024 * 1024), LIMITS)).toBeNull();
    });
  });

  describe('projectErrorText', () => {
    it('shows the text of the gateway code', () => {
      const err = new HttpErrorResponse({
        status: 409,
        error: { statusCode: 409, code: 'project_limit_reached', message: 'x' },
      });
      expect(english(projectErrorText(err))).toContain('maximum number of projects');
    });

    it('reads a 413 without a code (multer) as a file too large for a project', () => {
      const err = new HttpErrorResponse({ status: 413, error: { statusCode: 413 } });
      expect(projectErrorText(err)).toEqual({ key: 'errors.api.project_file_too_large' });
    });

    it('leaves other failures to the generic mapping', () => {
      expect(projectErrorText(new HttpErrorResponse({ status: 0 }))).toEqual({
        key: 'errors.network',
      });
    });
  });

  it('formats sizes in bytes, KB, MB and GB', () => {
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(2048)).toBe('2 KB');
    expect(formatBytes(5 * 1024 * 1024)).toBe('5.0 MB');
    expect(formatBytes(3 * 1024 * 1024 * 1024)).toBe('3.0 GB');
  });

  it('keeps polling for the pending statuses only', () => {
    for (const status of PROJECT_DOCUMENT_STATUSES) {
      expect(isPendingStatus(status), status).toBe(
        (PROJECT_DOCUMENT_PENDING_STATUSES as readonly string[]).includes(status),
      );
    }
    expect(hasPendingDocuments([doc(), doc({ status: 'failed', errorCode: 'no_text' })])).toBe(
      false,
    );
    expect(hasPendingDocuments([doc(), doc({ id: 'd-2', status: 'indexing' })])).toBe(true);
    expect(hasPendingDocuments([])).toBe(false);
  });

  it('has a text for every status and every failure code', () => {
    for (const status of PROJECT_DOCUMENT_STATUSES) {
      expect(english(statusText(status)), status).not.toBe('');
      expect(english(statusText(status)), status).not.toContain('projects.');
    }
    for (const code of PROJECT_DOCUMENT_ERROR_CODES) {
      const text = documentErrorText(doc({ status: 'failed', errorCode: code }));
      expect(text && english(text), code).toBeTruthy();
      expect(text && english(text), code).not.toContain('projects.');
    }
  });

  it('gives a reason only for a failed document, and a generic one for a code it does not know', () => {
    expect(documentErrorText(doc({ status: 'ready' }))).toBeNull();
    expect(documentErrorText(doc({ status: 'failed', errorCode: null }))).toEqual({
      key: 'errors.unknown',
    });
    expect(
      documentErrorText(
        doc({ status: 'failed', errorCode: 'something_new' as ProjectDocument['errorCode'] }),
      ),
    ).toEqual({ key: 'errors.unknown' });
  });

  it('reads an unknown status as failed', () => {
    expect(statusText('mystery' as ProjectDocument['status'])).toEqual({
      key: 'projects.status.failed',
    });
  });
});
