/**
 * Behaviour spec for the project page (`/projects/:id`) on
 * HttpTestingController, with a short poll interval and real timers:
 *   - the project and its documents with a status word per document, and a
 *     readable reason for every failure code of the contract;
 *   - polling while a document is queued, parsing or indexing, and not after
 *     (or after the page is gone), a failed refresh that does not stop it,
 *     and a vanished project that does;
 *   - upload from the file picker and by drag and drop, in the contract's
 *     multipart field, several files one after the other, the client-side
 *     refusals (type, empty, size) without a request, and the gateway's
 *     refusals by code;
 *   - delete after a confirmation.
 * Texts in English.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import {
  PROJECT_DOCUMENT_ERROR_CODES,
  PROJECT_UPLOAD_FIELD,
  type Project,
  type ProjectDocument,
  type ProjectDocumentErrorCode,
  type ProjectDocumentStatus,
} from '@polder-ai/shared-types';

import { environment } from '../../../environments/environment';
import { TRANSLATIONS } from '../../../testing/i18n-testing';
import { CapabilitiesService } from '../../services/capabilities.service';
import { PROJECT_POLL_INTERVAL_MS, ProjectDetailPageComponent } from './project-detail.component';

const POLL_MS = 15;
const PID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const URL_ = `${environment.apiBaseUrl}/api/projects/${PID}`;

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

function doc(n: number, over: Partial<ProjectDocument> = {}): ProjectDocument {
  return {
    id: `d-${n}`,
    projectId: PID,
    name: `Document ${n}.pdf`,
    extension: 'pdf',
    sizeBytes: 2048,
    createdAt: n,
    status: 'ready',
    errorCode: null,
    ...over,
  };
}

function failed(n: number, code: ProjectDocumentErrorCode): ProjectDocument {
  return doc(n, { status: 'failed', errorCode: code });
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function fileOf(name: string, bytes: number): File {
  return new File([new Uint8Array(bytes)], name);
}

describe('ProjectDetailPageComponent', () => {
  let fixture: ComponentFixture<unknown>;
  let http: HttpTestingController;
  let root: HTMLElement;

  async function open(): Promise<void> {
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([{ path: 'projects/:id', component: ProjectDetailPageComponent }]),
        { provide: PROJECT_POLL_INTERVAL_MS, useValue: POLL_MS },
        {
          provide: CapabilitiesService,
          useValue: {
            capabilities: signal({
              projects: { available: true, maxFileSizeMb: 1, allowedExtensions: ['pdf', 'txt'] },
            }).asReadonly(),
          },
        },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    const harness = await RouterTestingHarness.create();
    await harness.navigateByUrl(`/projects/${PID}`, ProjectDetailPageComponent);
    fixture = harness.fixture;
    root = fixture.nativeElement as HTMLElement;
  }

  /** Opens the page and answers its first load. */
  async function load(project_: Project, documents: ProjectDocument[]): Promise<void> {
    await open();
    http.expectOne(URL_).flush({ project: project_, documents });
    await settle();
  }

  async function settle(): Promise<void> {
    await fixture.whenStable();
    fixture.detectChanges();
    await fixture.whenStable();
  }

  /** Waits (real time) until the next poll has asked, then answers it. */
  async function answerNextPoll(project_: Project, documents: ProjectDocument[]): Promise<void> {
    await sleep(POLL_MS * 3);
    http.expectOne(URL_).flush({ project: project_, documents });
    await settle();
  }

  function q<T extends HTMLElement>(selector: string, within: ParentNode = root): T {
    const el = within.querySelector<T>(selector);
    if (!el) {
      throw new Error(`nothing matches ${selector}`);
    }
    return el;
  }

  function statusOf(id: string): string {
    return q(`[data-testid="document-${id}"] [data-testid="document-status"]`).textContent!.trim();
  }

  function pick(files: File[]): void {
    const input = q<HTMLInputElement>('[data-testid="project-file-input"]');
    Object.defineProperty(input, 'files', { configurable: true, value: files });
    input.dispatchEvent(new Event('change'));
  }

  function dragEvent(type: string, files: File[], types: string[] = ['Files']): Event {
    const event = new Event(type, { bubbles: true, cancelable: true });
    Object.defineProperty(event, 'dataTransfer', {
      value: { types, files, dropEffect: 'none' },
    });
    return event;
  }

  afterEach(() => {
    http.verify();
    fixture.destroy();
  });

  it('shows the project, its summary and its documents with a status word each', async () => {
    const statuses: ProjectDocumentStatus[] = ['queued', 'parsing', 'indexing', 'ready', 'failed'];
    const documents = statuses.map((status, i) =>
      doc(i + 1, { status, errorCode: status === 'failed' ? 'no_text' : null }),
    );
    await load(project({ documentCount: 5, totalBytes: 10 * 1024 }), documents);

    expect(q('[data-testid="project-name"]').textContent?.trim()).toBe('Contracts');
    expect(root.textContent).toContain('Documents: 5');
    expect(root.textContent).toContain('Size: 10 KB');
    expect(documents.map((d) => statusOf(d.id))).toEqual([
      'Waiting',
      'Reading',
      'Indexing',
      'Ready',
      'Failed',
    ]);
    expect(q('[data-testid="document-d-1"]').textContent).toContain('PDF · 2 KB');
    expect(q('[data-testid="project-back"]').getAttribute('href')).toBe('/projects');
    expect(root.querySelector('[data-testid="documents-empty"]')).toBeNull();
    // Stop the poll this state starts, before the afterEach check.
    fixture.destroy();
  });

  it('says why a document failed, in words, for every failure code of the contract', async () => {
    const documents = PROJECT_DOCUMENT_ERROR_CODES.map((code, i) => failed(i + 1, code));
    await load(project({ documentCount: documents.length }), documents);

    const english = TRANSLATIONS.en['projects'] as {
      document: { error: Record<string, string> };
    };
    PROJECT_DOCUMENT_ERROR_CODES.forEach((code, i) => {
      const reason = q(`[data-testid="document-d-${i + 1}"] [data-testid="document-error"]`);
      expect(reason.textContent?.trim(), code).toBe(english.document.error[code]);
      expect(reason.textContent, code).not.toMatch(/projects\.|_/);
    });
    expect(new Set(PROJECT_DOCUMENT_ERROR_CODES.map((c) => english.document.error[c])).size).toBe(
      PROJECT_DOCUMENT_ERROR_CODES.length,
    );
    // A failed document is final: nothing to poll.
    await sleep(POLL_MS * 3);
    http.expectNone(URL_);
  });

  it('shows the scanned-PDF reason with the OCR hint', async () => {
    await load(project({ documentCount: 1 }), [failed(1, 'no_text')]);
    expect(q('[data-testid="document-error"]').textContent).toContain('text recognition (OCR)');
  });

  it('says so when the project has no documents yet', async () => {
    await load(project(), []);
    expect(q('[data-testid="documents-empty"]').textContent).toContain('no documents yet');
  });

  it('shows the gateway reason when the project cannot be loaded', async () => {
    await open();
    http
      .expectOne(URL_)
      .flush(
        { statusCode: 404, code: 'project_not_found', message: 'x' },
        { status: 404, statusText: 'Not Found' },
      );
    await settle();
    const alert = q('[data-testid="project-error"]');
    expect(alert.getAttribute('role')).toBe('alert');
    expect(alert.textContent).toContain('This project no longer exists.');
    expect(root.querySelector('[data-testid="project-upload"]')).toBeNull();
    expect(root.querySelector('[data-testid="project-loading"]')).toBeNull();
  });

  describe('polling', () => {
    it('keeps asking while a document is processed, then stops when none is', async () => {
      await load(project({ documentCount: 1 }), [doc(1, { status: 'queued' })]);
      expect(statusOf('d-1')).toBe('Waiting');

      await answerNextPoll(project({ documentCount: 1 }), [doc(1, { status: 'parsing' })]);
      expect(statusOf('d-1')).toBe('Reading');

      await answerNextPoll(project({ documentCount: 1 }), [doc(1, { status: 'indexing' })]);
      expect(statusOf('d-1')).toBe('Indexing');

      await answerNextPoll(project({ documentCount: 1 }), [doc(1, { status: 'ready' })]);
      expect(statusOf('d-1')).toBe('Ready');

      await sleep(POLL_MS * 4);
      http.expectNone(URL_);
    });

    it('announces a document that becomes ready to screen readers', async () => {
      await load(project({ documentCount: 1 }), [doc(1, { status: 'indexing' })]);
      expect(q('[data-testid="project-live"]').textContent?.trim()).toBe('');
      await answerNextPoll(project({ documentCount: 1 }), [doc(1, { status: 'ready' })]);
      expect(q('[data-testid="project-live"]').textContent?.trim()).toBe('Document 1.pdf: Ready');
    });

    it('announces a document that fails', async () => {
      await load(project({ documentCount: 1 }), [doc(1, { status: 'parsing' })]);
      await answerNextPoll(project({ documentCount: 1 }), [failed(1, 'parse_failed')]);
      expect(q('[data-testid="project-live"]').textContent?.trim()).toBe('Document 1.pdf: Failed');
      expect(q('[data-testid="document-error"]').textContent).toContain('password');
    });

    it('does not poll when every document is final', async () => {
      await load(project({ documentCount: 2 }), [doc(1), failed(2, 'index_failed')]);
      await sleep(POLL_MS * 4);
      http.expectNone(URL_);
    });

    it('warns when a refresh fails, keeps asking, and clears the warning on success', async () => {
      await load(project({ documentCount: 1 }), [doc(1, { status: 'parsing' })]);
      await sleep(POLL_MS * 3);
      http.expectOne(URL_).flush(null, { status: 502, statusText: 'Bad Gateway' });
      await settle();
      expect(q('[data-testid="project-poll-failed"]').textContent).toContain(
        'could not be refreshed',
      );
      // The documents on screen stay.
      expect(statusOf('d-1')).toBe('Reading');

      await answerNextPoll(project({ documentCount: 1 }), [doc(1, { status: 'ready' })]);
      expect(root.querySelector('[data-testid="project-poll-failed"]')).toBeNull();
      expect(statusOf('d-1')).toBe('Ready');
    });

    it('stops and shows the reason when the project vanishes while polling', async () => {
      await load(project({ documentCount: 1 }), [doc(1, { status: 'queued' })]);
      await sleep(POLL_MS * 3);
      http
        .expectOne(URL_)
        .flush(
          { statusCode: 404, code: 'project_not_found', message: 'x' },
          { status: 404, statusText: 'Not Found' },
        );
      await settle();
      expect(q('[data-testid="project-error"]').textContent).toContain('no longer exists');
      await sleep(POLL_MS * 4);
      http.expectNone(URL_);
    });

    it('stops polling when the page goes away', async () => {
      await load(project({ documentCount: 1 }), [doc(1, { status: 'queued' })]);
      fixture.destroy();
      await sleep(POLL_MS * 4);
      http.expectNone(URL_);
    });
  });

  describe('upload', () => {
    it('offers the allowed types and the size limit, and filters the file picker by them', async () => {
      await load(project(), []);
      expect(q('[data-testid="project-upload"]').textContent).toContain(
        'Allowed file types: pdf, txt. At most 1 MB per file.',
      );
      expect(q<HTMLInputElement>('[data-testid="project-file-input"]').accept).toBe('.pdf,.txt');
      expect(q<HTMLInputElement>('[data-testid="project-file-input"]').multiple).toBe(true);
    });

    it('sends a chosen file in the contract field, shows it as waiting and starts polling', async () => {
      await load(project(), []);
      pick([fileOf('Plan.pdf', 500)]);
      await settle();
      expect(q('[data-testid="project-uploads"]').textContent).toContain('Uploading Plan.pdf');

      const req = http.expectOne(`${URL_}/documents`);
      expect(req.request.method).toBe('POST');
      const body = req.request.body as FormData;
      expect([...body.keys()]).toEqual([PROJECT_UPLOAD_FIELD]);
      expect((body.get(PROJECT_UPLOAD_FIELD) as File).name).toBe('Plan.pdf');
      req.flush(
        {
          document: doc(7, { name: 'Plan.pdf', status: 'queued', sizeBytes: 500 }),
          project: project({ documentCount: 1, totalBytes: 500 }),
        },
        { status: 202, statusText: 'Accepted' },
      );
      await settle();

      expect(root.querySelector('[data-testid="project-uploads"]')).toBeNull();
      expect(statusOf('d-7')).toBe('Waiting');
      expect(root.textContent).toContain('Documents: 1');

      await answerNextPoll(project({ documentCount: 1, totalBytes: 500 }), [
        doc(7, { name: 'Plan.pdf', status: 'ready', sizeBytes: 500 }),
      ]);
      expect(statusOf('d-7')).toBe('Ready');
    });

    it('accepts a file dropped on the zone, and marks the zone while a file is over it', async () => {
      await load(project(), []);
      const zone = q('[data-testid="project-upload"]');
      zone.dispatchEvent(dragEvent('dragenter', []));
      await settle();
      expect(zone.classList.contains('upload-dragover')).toBe(true);
      expect(zone.textContent).toContain('Drop the files to add them');

      zone.dispatchEvent(dragEvent('drop', [fileOf('Notes.txt', 100)]));
      await settle();
      expect(zone.classList.contains('upload-dragover')).toBe(false);
      const req = http.expectOne(`${URL_}/documents`);
      expect((req.request.body as FormData).get(PROJECT_UPLOAD_FIELD)).toBeInstanceOf(File);
      req.flush(
        { document: doc(1, { name: 'Notes.txt', extension: 'txt' }), project: project() },
        { status: 202, statusText: 'Accepted' },
      );
      await settle();
    });

    it('ignores a drag that carries no files', async () => {
      await load(project(), []);
      const zone = q('[data-testid="project-upload"]');
      const event = dragEvent('dragenter', [], ['text/plain']);
      zone.dispatchEvent(event);
      await settle();
      expect(event.defaultPrevented).toBe(false);
      expect(zone.classList.contains('upload-dragover')).toBe(false);
    });

    it('sends several files one after the other, in order', async () => {
      await load(project(), []);
      pick([fileOf('A.pdf', 10), fileOf('B.pdf', 10)]);
      await settle();
      const first = http.expectOne(`${URL_}/documents`);
      expect(((first.request.body as FormData).get(PROJECT_UPLOAD_FIELD) as File).name).toBe(
        'A.pdf',
      );
      // The second waits for the first.
      http.expectNone(`${URL_}/documents`);
      first.flush(
        { document: doc(1, { name: 'A.pdf', status: 'queued' }), project: project() },
        { status: 202, statusText: 'Accepted' },
      );
      await settle();
      const second = http.expectOne(`${URL_}/documents`);
      expect(((second.request.body as FormData).get(PROJECT_UPLOAD_FIELD) as File).name).toBe(
        'B.pdf',
      );
      second.flush(
        { document: doc(2, { name: 'B.pdf', status: 'queued' }), project: project() },
        { status: 202, statusText: 'Accepted' },
      );
      await settle();
      expect(root.querySelectorAll('.docs > li').length).toBe(2);
      fixture.destroy();
    });

    it('refuses files the limits rule out, without a request, naming each file', async () => {
      await load(project(), []);
      pick([
        fileOf('Sheet.xlsx', 100),
        fileOf('Empty.pdf', 0),
        fileOf('Huge.pdf', 1024 * 1024 + 1),
      ]);
      await settle();
      http.expectNone(`${URL_}/documents`);
      const messages = Array.from(root.querySelectorAll('[data-testid="upload-failed"]')).map(
        (el) => el.textContent?.trim(),
      );
      expect(messages).toEqual([
        'Sheet.xlsx: This file type is not allowed. Allowed types: pdf, txt.',
        'Empty.pdf: The file is empty.',
        'Huge.pdf: The file is too large (at most 1 MB).',
      ]);
    });

    it('shows the gateway reason next to the file and lets the user dismiss it', async () => {
      await load(project(), []);
      pick([fileOf('Plan.pdf', 100)]);
      await settle();
      http
        .expectOne(`${URL_}/documents`)
        .flush(
          { statusCode: 409, code: 'project_storage_limit_reached', message: 'x' },
          { status: 409, statusText: 'Conflict' },
        );
      await settle();
      const failure = q('[data-testid="upload-failed"]');
      expect(failure.getAttribute('role')).toBe('alert');
      expect(failure.textContent?.trim()).toBe(
        'Plan.pdf: Your projects have reached the storage limit. Delete documents to free up space.',
      );
      expect(root.querySelector('.docs')).toBeNull();

      const dismiss = q<HTMLButtonElement>('[data-testid="project-uploads"] button');
      expect(dismiss.getAttribute('aria-label')).toBe('Dismiss the message about Plan.pdf');
      dismiss.click();
      await settle();
      expect(root.querySelector('[data-testid="project-uploads"]')).toBeNull();
    });

    it('reads a 413 without a code as a file too large for a project', async () => {
      await load(project(), []);
      pick([fileOf('Plan.pdf', 100)]);
      await settle();
      http
        .expectOne(`${URL_}/documents`)
        .flush(
          { statusCode: 413, message: 'File too large' },
          { status: 413, statusText: 'Payload Too Large' },
        );
      await settle();
      expect(q('[data-testid="upload-failed"]').textContent).toContain(
        'The file is too large for a project.',
      );
    });
  });

  describe('delete a document', () => {
    function dialog(): HTMLElement | null {
      return root.querySelector('.dialog:not(.dialog-leave)');
    }

    it('asks first, and sends nothing on cancel', async () => {
      await load(project({ documentCount: 1 }), [doc(1)]);
      const button = q<HTMLButtonElement>('[data-testid="document-delete"]');
      expect(button.getAttribute('aria-label')).toBe('Delete document Document 1.pdf');
      button.click();
      await settle();
      expect(dialog()?.querySelector('.message')?.textContent).toContain(
        '“Document 1.pdf” is removed from this project',
      );
      q<HTMLButtonElement>('.btn-cancel', dialog()!).click();
      await settle();
      http.expectNone(`${URL_}/documents/d-1`);
      expect(root.querySelectorAll('.docs > li').length).toBe(1);
    });

    it('deletes after the confirmation and updates the counts', async () => {
      await load(project({ documentCount: 2, totalBytes: 4096 }), [doc(1), doc(2)]);
      q<HTMLButtonElement>('[data-testid="document-d-1"] [data-testid="document-delete"]').click();
      await settle();
      q<HTMLButtonElement>('.btn-confirm', dialog()!).click();
      await settle();
      const req = http.expectOne(`${URL_}/documents/d-1`);
      expect(req.request.method).toBe('DELETE');
      req.flush({ id: 'd-1', project: project({ documentCount: 1, totalBytes: 2048 }) });
      await settle();
      expect(root.querySelector('[data-testid="document-d-1"]')).toBeNull();
      expect(root.querySelectorAll('.docs > li').length).toBe(1);
      expect(root.textContent).toContain('Documents: 1');
    });

    it('keeps the document and says why when the delete fails', async () => {
      await load(project({ documentCount: 1 }), [doc(1)]);
      q<HTMLButtonElement>('[data-testid="document-delete"]').click();
      await settle();
      q<HTMLButtonElement>('.btn-confirm', dialog()!).click();
      await settle();
      http
        .expectOne(`${URL_}/documents/d-1`)
        .flush(
          { statusCode: 404, code: 'project_document_not_found', message: 'x' },
          { status: 404, statusText: 'Not Found' },
        );
      await settle();
      expect(q('[data-testid="project-action-error"]').textContent).toContain(
        'no longer exists in the project',
      );
      expect(root.querySelector('[data-testid="document-d-1"]')).not.toBeNull();
    });
  });
});
