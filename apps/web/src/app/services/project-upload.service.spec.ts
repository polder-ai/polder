/**
 * Spec for the shared project upload (ProjectUploadService): progress steps,
 * then one result: `done` (with the outcome and the number of old documents a
 * replace could not delete), `conflict` (409 `project_document_name_conflict`
 * with the ids), or `failed` with the text for the refusal. Never an error.
 */

import { HttpEventType, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type { Project, ProjectDocument } from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { ProjectUploadService, type ProjectUploadStep } from './project-upload.service';

const PID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const URL_ = `${environment.apiBaseUrl}/api/projects/${PID}/documents`;

const PROJECT: Project = {
  id: PID,
  name: 'Contracts',
  createdAt: 1,
  updatedAt: 1,
  documentCount: 1,
  totalBytes: 11,
};
const DOCUMENT: ProjectDocument = {
  id: 'd-1',
  projectId: PID,
  name: 'Contract.pdf',
  extension: 'pdf',
  sizeBytes: 11,
  createdAt: 2,
  status: 'queued',
  errorCode: null,
};
const FILE = new File(['hello world'], 'Contract.pdf');

describe('ProjectUploadService', () => {
  let service: ProjectUploadService;
  let http: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
      ],
    });
    service = TestBed.inject(ProjectUploadService);
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => http.verify());

  function steps(...args: Parameters<ProjectUploadService['send']>): ProjectUploadStep[] {
    const seen: ProjectUploadStep[] = [];
    service.send(...args).subscribe((step) => seen.push(step));
    return seen;
  }

  it('reports progress and then the answer with the number of documents not replaced', () => {
    const seen = steps(PID, FILE, 'replace', ['d-0']);
    const req = http.expectOne(`${URL_}?onNameConflict=replace&replaceIds=d-0`);
    req.event({ type: HttpEventType.UploadProgress, loaded: 5, total: 10 });
    req.flush(
      {
        document: DOCUMENT,
        project: PROJECT,
        outcome: 'replaced',
        notReplacedDocumentIds: ['d-0', 'd-9'],
      },
      { status: 202, statusText: 'Accepted' },
    );
    expect(seen).toHaveLength(2);
    expect(seen[0]).toEqual({ kind: 'progress', percent: 50 });
    expect(seen[1]).toMatchObject({ kind: 'done', notReplaced: 2 });
  });

  it('answers a duplicate as done with its outcome', async () => {
    const result = service.sendAndWait(PID, FILE);
    http
      .expectOne(URL_)
      .flush(
        { document: { ...DOCUMENT, status: 'ready' }, project: PROJECT, outcome: 'duplicate' },
        { status: 200, statusText: 'OK' },
      );
    const done = await result;
    expect(done.kind).toBe('done');
    expect(done.kind === 'done' && done.response.outcome).toBe('duplicate');
  });

  it('turns a successful answer without a body into a failure, so a waiting caller is released', async () => {
    const seen = steps(PID, FILE);
    const waited = service.sendAndWait(PID, FILE);
    const [first, second] = http.match(URL_);
    first!.flush(null, { status: 202, statusText: 'Accepted' });
    second!.flush(null, { status: 200, statusText: 'OK' });
    expect(seen).toEqual([{ kind: 'failed', reason: { key: 'errors.unknown' } }]);
    await expect(waited).resolves.toMatchObject({ kind: 'failed' });
  });

  it('turns a name conflict into a question with the ids it lists (#314)', async () => {
    const result = service.sendAndWait(PID, FILE);
    http
      .expectOne(URL_)
      .flush(
        { code: 'project_document_name_conflict', conflictingDocumentIds: ['d-1', 'd-2'] },
        { status: 409, statusText: 'Conflict' },
      );
    expect(await result).toEqual({ kind: 'conflict', conflictIds: ['d-1', 'd-2'] });
  });

  it('turns any other refusal into the text for its code, without erroring', async () => {
    const result = service.sendAndWait(PID, FILE);
    http
      .expectOne(URL_)
      .flush({ code: 'project_file_too_large' }, { status: 413, statusText: 'Too Large' });
    const failed = await result;
    expect(failed.kind).toBe('failed');
    expect(failed.kind === 'failed' && failed.reason.key).toBe('errors.api.project_file_too_large');
  });
});
