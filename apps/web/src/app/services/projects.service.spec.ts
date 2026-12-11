/**
 * Unit tests for `ProjectsService` against HttpTestingController: the routes
 * and bodies of every call, the multipart upload (field PROJECT_UPLOAD_FIELD),
 * the shared project list that every call keeps current (newest change
 * first), ids encoded into the path, the gateway headers, and a policy 403
 * becoming a reported AccessDeniedError while any other failure keeps its
 * body for the error text.
 */

import {
  HttpErrorResponse,
  HttpEventType,
  provideHttpClient,
  withInterceptors,
} from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { firstValueFrom } from 'rxjs';
import { PROJECT_UPLOAD_FIELD, type Project, type ProjectDocument } from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { apiInterceptor } from '../http/api-transport';
import { ACCESS_DENIALS, AccessDeniedError } from './access.util';
import { ProjectsService } from './projects.service';

const BASE = `${environment.apiBaseUrl}/api/projects`;
const PID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const DID = '9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d';

function project(over: Partial<Project> = {}): Project {
  return {
    id: PID,
    name: 'Contracts',
    createdAt: 1,
    updatedAt: 1,
    documentCount: 0,
    totalBytes: 0,
    ...over,
  };
}

function document_(over: Partial<ProjectDocument> = {}): ProjectDocument {
  return {
    id: DID,
    projectId: PID,
    name: 'Contract.pdf',
    extension: 'pdf',
    sizeBytes: 11,
    createdAt: 2,
    status: 'queued',
    errorCode: null,
    ...over,
  };
}

describe('ProjectsService', () => {
  let service: ProjectsService;
  let http: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        ProjectsService,
        provideHttpClient(withInterceptors([apiInterceptor])),
        provideHttpClientTesting(),
      ],
    });
    service = TestBed.inject(ProjectsService);
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => http.verify());

  it('lists the projects, newest change first, and marks the list loaded', async () => {
    expect(service.loaded()).toBe(false);
    const result = firstValueFrom(service.list());
    const req = http.expectOne(BASE);
    expect(req.request.method).toBe('GET');
    expect(req.request.headers.get('X-Request-ID')).toMatch(/^[0-9a-f-]{36}$/);
    expect(req.request.withCredentials).toBe(true);
    req.flush({
      projects: [project({ id: 'a', updatedAt: 1 }), project({ id: 'b', updatedAt: 9 })],
    });
    await result;
    expect(service.projects().map((p) => p.id)).toEqual(['b', 'a']);
    expect(service.loaded()).toBe(true);
  });

  it('creates a project and puts it on top of the list', async () => {
    const result = firstValueFrom(service.create('Contracts'));
    const req = http.expectOne(BASE);
    expect(req.request.method).toBe('POST');
    expect(req.request.body).toEqual({ name: 'Contracts' });
    req.flush({ project: project({ updatedAt: 5 }) }, { status: 201, statusText: 'Created' });
    expect((await result).project.name).toBe('Contracts');
    expect(service.projects().map((p) => p.id)).toEqual([PID]);
  });

  it('renames a project in place', async () => {
    const first = firstValueFrom(service.create('Old'));
    http.expectOne(BASE).flush({ project: project({ name: 'Old', updatedAt: 1 }) });
    await first;

    const result = firstValueFrom(service.rename(PID, 'New'));
    const req = http.expectOne(`${BASE}/${PID}`);
    expect(req.request.method).toBe('PATCH');
    expect(req.request.body).toEqual({ name: 'New' });
    req.flush({ project: project({ name: 'New', updatedAt: 7 }) });
    await result;
    expect(service.projects().map((p) => p.name)).toEqual(['New']);
  });

  it('deletes a project and takes it off the list', async () => {
    const first = firstValueFrom(service.create('Gone'));
    http.expectOne(BASE).flush({ project: project() });
    await first;

    const result = firstValueFrom(service.remove(PID));
    const req = http.expectOne(`${BASE}/${PID}`);
    expect(req.request.method).toBe('DELETE');
    req.flush({ id: PID, deletedDocuments: 2 });
    expect((await result).deletedDocuments).toBe(2);
    expect(service.projects()).toEqual([]);
  });

  it('reads one project with its documents, refreshing the counts in the list', async () => {
    const first = firstValueFrom(service.create('Contracts'));
    http.expectOne(BASE).flush({ project: project() });
    await first;

    const result = firstValueFrom(service.detail(PID));
    const req = http.expectOne(`${BASE}/${PID}`);
    expect(req.request.method).toBe('GET');
    req.flush({
      project: project({ documentCount: 1, totalBytes: 11 }),
      documents: [document_({ status: 'ready' })],
    });
    expect((await result).documents[0]?.status).toBe('ready');
    expect(service.projects()[0]?.documentCount).toBe(1);
  });

  it('does not add a project it was not asked to list when reading its detail', async () => {
    const result = firstValueFrom(service.detail(PID));
    http.expectOne(`${BASE}/${PID}`).flush({ project: project(), documents: [] });
    await result;
    expect(service.projects()).toEqual([]);
  });

  it('uploads one file as multipart in the contract field, under its own name', async () => {
    const file = new File(['hello world'], 'Contract.pdf', { type: 'application/pdf' });
    const result = firstValueFrom(service.upload(PID, file));
    const req = http.expectOne(`${BASE}/${PID}/documents`);
    expect(req.request.method).toBe('POST');
    const body = req.request.body as FormData;
    expect(body).toBeInstanceOf(FormData);
    expect([...body.keys()]).toEqual([PROJECT_UPLOAD_FIELD]);
    expect((body.get(PROJECT_UPLOAD_FIELD) as File).name).toBe('Contract.pdf');
    // The browser sets the multipart boundary; a fixed Content-Type would break it.
    expect(req.request.headers.has('Content-Type')).toBe(false);
    req.flush(
      { document: document_(), project: project({ documentCount: 1, totalBytes: 11 }) },
      { status: 202, statusText: 'Accepted' },
    );
    expect((await result).document.status).toBe('queued');
    expect(service.projects()[0]?.documentCount).toBe(1);
  });

  it('reports the share of the bytes sent while uploading, then the answer', async () => {
    const file = new File(['hello world'], 'Contract.pdf', { type: 'application/pdf' });
    const events: unknown[] = [];
    const done = new Promise<void>((resolve, reject) =>
      service.uploadWithProgress(PID, file).subscribe({
        next: (event) => events.push(event),
        error: reject,
        complete: resolve,
      }),
    );
    const req = http.expectOne(`${BASE}/${PID}/documents`);
    expect(req.request.reportProgress).toBe(true);
    req.event({ type: HttpEventType.UploadProgress, loaded: 45, total: 100 });
    req.event({ type: HttpEventType.UploadProgress, loaded: 7 });
    req.flush(
      { document: document_(), project: project({ documentCount: 1 }) },
      { status: 202, statusText: 'Accepted' },
    );
    await done;
    expect(events).toEqual([
      { type: 'progress', percent: 45 },
      { type: 'progress', percent: null },
      {
        type: 'done',
        response: { document: document_(), project: project({ documentCount: 1 }) },
      },
    ]);
    expect(service.projects()[0]?.documentCount).toBe(1);
  });

  it('errors when a successful answer has no body, instead of completing without one', async () => {
    const file = new File(['hello world'], 'Contract.pdf', { type: 'application/pdf' });
    const events: unknown[] = [];
    const outcome = new Promise<unknown>((resolve) =>
      service.uploadWithProgress(PID, file).subscribe({
        next: (event) => events.push(event),
        error: resolve,
        complete: () => resolve('completed'),
      }),
    );
    http.expectOne(`${BASE}/${PID}/documents`).flush(null, { status: 202, statusText: 'Accepted' });
    expect(await outcome).toBeInstanceOf(Error);
    expect(events).toEqual([]);
    expect(service.projects()).toEqual([]);
  });

  it('sends the name-conflict choice as a query parameter only when there is one (#314)', async () => {
    const file = new File(['hello world'], 'Contract.pdf', { type: 'application/pdf' });
    for (const choice of ['replace', 'keep'] as const) {
      const result = firstValueFrom(service.upload(PID, file, choice));
      const req = http.expectOne(`${BASE}/${PID}/documents?onNameConflict=${choice}`);
      expect(req.request.method).toBe('POST');
      req.flush(
        {
          document: document_(),
          project: project({ documentCount: 1 }),
          outcome: choice === 'replace' ? 'replaced' : 'added',
        },
        { status: 202, statusText: 'Accepted' },
      );
      await result;
    }
    const plain = firstValueFrom(service.upload(PID, file));
    const req = http.expectOne(`${BASE}/${PID}/documents`);
    expect(req.request.params.keys()).toEqual([]);
    req.flush(
      { document: document_(), project: project({ documentCount: 1 }), outcome: 'duplicate' },
      { status: 200, statusText: 'OK' },
    );
    expect((await plain).outcome).toBe('duplicate');
  });

  it('sends the ids to replace, comma-separated, only with replace (#314)', async () => {
    const file = new File(['hello world'], 'Contract.pdf', { type: 'application/pdf' });
    const answer = { document: document_(), project: project({ documentCount: 1 }) };
    const replaced = firstValueFrom(service.upload(PID, file, 'replace', ['d-1', 'd-2']));
    http
      .expectOne(`${BASE}/${PID}/documents?onNameConflict=replace&replaceIds=d-1,d-2`)
      .flush({ ...answer, outcome: 'replaced' }, { status: 202, statusText: 'Accepted' });
    await replaced;
    const kept = firstValueFrom(service.upload(PID, file, 'keep', ['d-1']));
    http
      .expectOne(`${BASE}/${PID}/documents?onNameConflict=keep`)
      .flush({ ...answer, outcome: 'added' }, { status: 202, statusText: 'Accepted' });
    await kept;
  });

  it('deletes a document and refreshes the project counts', async () => {
    const result = firstValueFrom(service.removeDocument(PID, DID));
    const req = http.expectOne(`${BASE}/${PID}/documents/${DID}`);
    expect(req.request.method).toBe('DELETE');
    req.flush({ id: DID, project: project({ documentCount: 0 }) });
    expect((await result).id).toBe(DID);
    expect(service.projects()[0]?.documentCount).toBe(0);
  });

  describe("a chat's own project (#413)", () => {
    const TID = '0b9a8c7d-6e5f-4a3b-8c2d-1e0f9a8b7c6d';
    const CHAT = '5c4b3a29-1807-4f6e-8d5c-4b3a29180716';

    it('finds or makes it with a POST without body, and keeps it out of the list', async () => {
      const result = firstValueFrom(service.conversation(TID));
      const req = http.expectOne(`${BASE}/conversations/${TID}`);
      expect(req.request.method).toBe('POST');
      expect(req.request.body).toBeNull();
      req.flush(
        { project: project({ id: CHAT, name: 'Chat' }) },
        { status: 201, statusText: 'Created' },
      );
      expect((await result).project.id).toBe(CHAT);
      expect(service.projects()).toEqual([]);

      // An upload into it, or a delete in it, does not put it in the list either.
      const upload = firstValueFrom(service.upload(CHAT, new File(['x'], 'a.txt')));
      http
        .expectOne(`${BASE}/${CHAT}/documents`)
        .flush({ document: document_({ projectId: CHAT }), project: project({ id: CHAT }) });
      await upload;
      const removal = firstValueFrom(service.removeDocument(CHAT, DID));
      http
        .expectOne(`${BASE}/${CHAT}/documents/${DID}`)
        .flush({ id: DID, project: project({ id: CHAT }) });
      await removal;
      expect(service.projects()).toEqual([]);
    });

    it('reads it with its documents by thread, encoded, and keeps it out of the list', async () => {
      const result = firstValueFrom(service.conversationDetail('a/b'));
      const req = http.expectOne(`${BASE}/conversations/a%2Fb`);
      expect(req.request.method).toBe('GET');
      req.flush({ project: project({ id: CHAT }), documents: [document_({ projectId: CHAT })] });
      expect((await result).documents).toHaveLength(1);
      expect(service.projects()).toEqual([]);
    });

    it('fails with the 404 while the chat has no files', async () => {
      const result = firstValueFrom(service.conversationDetail(TID)).catch((e: unknown) => e);
      http
        .expectOne(`${BASE}/conversations/${TID}`)
        .flush({ code: 'project_not_found' }, { status: 404, statusText: 'Not Found' });
      const err = (await result) as HttpErrorResponse;
      expect(err).toBeInstanceOf(HttpErrorResponse);
      expect(err.status).toBe(404);
    });
  });

  it('encodes ids into the path', async () => {
    const result = firstValueFrom(service.detail('a/b c')).catch(() => undefined);
    http.expectOne(`${BASE}/a%2Fb%20c`).flush(null, { status: 404, statusText: 'Not Found' });
    await result;
  });

  it('turns a policy 403 into a reported AccessDeniedError', async () => {
    const denials = TestBed.inject(ACCESS_DENIALS);
    const body = {
      statusCode: 403,
      code: 'feature_not_granted',
      message: 'No documents.',
      feature: 'documents',
    };
    const result = firstValueFrom(service.list()).catch((e: unknown) => e);
    http.expectOne(BASE).flush(body, { status: 403, statusText: 'Forbidden' });
    const err = await result;
    expect(err).toBeInstanceOf(AccessDeniedError);
    expect((err as AccessDeniedError).body.code).toBe('feature_not_granted');
    expect(denials()?.body.code).toBe('feature_not_granted');
  });

  it('keeps any other failure as it is, with its body for the error text', async () => {
    const result = firstValueFrom(service.create('x')).catch((e: unknown) => e);
    http
      .expectOne(BASE)
      .flush(
        { statusCode: 409, code: 'project_limit_reached', message: 'Too many.' },
        { status: 409, statusText: 'Conflict' },
      );
    const err = await result;
    expect(err).toBeInstanceOf(HttpErrorResponse);
    expect((err as HttpErrorResponse).error.code).toBe('project_limit_reached');
    expect(service.projects()).toEqual([]);
  });

  it('leaves a generic 403 (no policy code) as an HttpErrorResponse', async () => {
    const result = firstValueFrom(service.list()).catch((e: unknown) => e);
    http
      .expectOne(BASE)
      .flush({ statusCode: 403, message: 'Forbidden resource' }, { status: 403, statusText: 'x' });
    expect(await result).toBeInstanceOf(HttpErrorResponse);
  });
});
