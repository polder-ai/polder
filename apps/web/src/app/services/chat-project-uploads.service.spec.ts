/**
 * Spec for the composer's project uploads (ChatProjectUploads): the chip's
 * walk from "uploading" with the real share sent through "reading" and
 * "indexing" to "ready" (status polled with fake timers), a duplicate that is
 * ready at once, a failed document, a failed upload that can be retried, a
 * refused file that cannot, the replace-or-keep question for a taken name
 * (#314), cancelling a chip, the switch of "Answer from" to the file's project
 * with its announcement, and no upload without a selected project.
 */

import { HttpEventType, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type { CapabilitiesResponse, Project, ProjectDocument } from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { CapabilitiesService } from './capabilities.service';
import { ChatProjectUploads } from './chat-project-uploads.service';
import { ChatService } from './chat.service';
import { PROJECT_POLL_INTERVAL_MS } from './project-polling.service';
import { ProjectsService } from './projects.service';

const BASE = `${environment.apiBaseUrl}/api/projects`;
const PID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const OTHER = '7a6b5c4d-3e2f-4a1b-9c8d-7e6f5a4b3c2d';
const POST = `${BASE}/${PID}/documents`;
const INTERVAL = 500;

function project(id: string, name: string): Project {
  return { id, name, createdAt: 1, updatedAt: 1, documentCount: 1, totalBytes: 11 };
}

function doc(over: Partial<ProjectDocument> = {}): ProjectDocument {
  return {
    id: 'd-1',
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

const ACCEPTED = { status: 202, statusText: 'Accepted' };
const FILE = new File(['hello world'], 'Contract.pdf');

describe('ChatProjectUploads', () => {
  let store: ChatProjectUploads;
  let http: HttpTestingController;
  let chosen: ReturnType<typeof signal<string | null>>;
  let selectProject: ReturnType<typeof vi.fn>;

  async function setup(caps: CapabilitiesResponse | null = null): Promise<void> {
    vi.useFakeTimers();
    chosen = signal<string | null>(PID);
    selectProject = vi.fn((id: string | null) => chosen.set(id));
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
        ChatProjectUploads,
        { provide: PROJECT_POLL_INTERVAL_MS, useValue: INTERVAL },
        {
          provide: CapabilitiesService,
          useValue: {
            capabilities: signal(
              caps ?? {
                projects: { available: true, maxFileSizeMb: 1, allowedExtensions: ['pdf', 'txt'] },
              },
            ).asReadonly(),
          },
        },
        { provide: ChatService, useValue: { projectId: chosen.asReadonly(), selectProject } },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    store = TestBed.inject(ChatProjectUploads);
    // The project picker loads the list; the store reads the name from it.
    TestBed.inject(ProjectsService).list().subscribe();
    http.expectOne(BASE).flush({ projects: [project(PID, 'Contracts'), project(OTHER, 'HR')] });
  }

  async function flushed(): Promise<void> {
    await vi.advanceTimersByTimeAsync(0);
  }

  async function nextPoll(documents: ProjectDocument[], id = PID): Promise<void> {
    await vi.advanceTimersByTimeAsync(INTERVAL);
    http.expectOne(`${BASE}/${id}`).flush({ project: project(id, 'Contracts'), documents });
    await flushed();
  }

  function chip() {
    const [first] = store.uploads();
    if (!first) {
      throw new Error('no chip');
    }
    return first;
  }

  afterEach(() => {
    http.verify();
    vi.useRealTimers();
  });

  it('is offered only when projects are available, and targets the selected project by name', async () => {
    await setup();
    expect(store.offered()).toBe(true);
    expect(store.target()).toEqual({ id: PID, name: 'Contracts' });
    expect(store.accept()).toBe('.pdf,.txt');
    chosen.set(null);
    expect(store.target()).toBeNull();
  });

  it('does nothing without a selected project', async () => {
    await setup();
    chosen.set(null);
    store.add(FILE);
    http.expectNone(POST);
    expect(store.uploads()).toEqual([]);
  });

  it('walks uploading (real progress) -> reading -> indexing -> ready, announcing the milestones', async () => {
    await setup();
    store.add(FILE);
    expect(chip()).toMatchObject({ phase: 'uploading', percent: 0, projectName: 'Contracts' });
    expect(store.announcement()).toBe('Uploading Contract.pdf to project Contracts.');

    const req = http.expectOne(POST);
    req.event({ type: HttpEventType.UploadProgress, loaded: 45, total: 100 });
    expect(chip()).toMatchObject({ phase: 'uploading', percent: 45 });
    req.flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    expect(chip().phase).toBe('reading');

    await nextPoll([doc({ status: 'parsing' })]);
    expect(chip().phase).toBe('reading');
    await nextPoll([doc({ status: 'indexing' })]);
    expect(chip().phase).toBe('indexing');
    await nextPoll([doc({ status: 'ready' })]);
    expect(chip()).toMatchObject({ phase: 'ready', duplicate: false });
    expect(store.announcement()).toBe('Contract.pdf is ready to ask about.');
    expect(selectProject).not.toHaveBeenCalled();

    // Nothing left to wait for: no more polling.
    await vi.advanceTimersByTimeAsync(INTERVAL * 3);
    http.expectNone(`${BASE}/${PID}`);
  });

  it('shows a file the project already holds as ready, as a duplicate', async () => {
    await setup();
    store.add(FILE);
    http.expectOne(POST).flush(
      {
        document: doc({ status: 'ready' }),
        project: project(PID, 'Contracts'),
        outcome: 'duplicate',
      },
      { status: 200, statusText: 'OK' },
    );
    await flushed();
    expect(chip()).toMatchObject({ phase: 'ready', duplicate: true });
    expect(store.announcement()).toBe('Contract.pdf is already in project Contracts.');
  });

  it('switches "Answer from" to the file\'s project once it is ready, and says so', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    // The user picks another project while the file is being read.
    chosen.set(OTHER);
    await nextPoll([doc({ status: 'ready' })]);
    expect(selectProject).toHaveBeenCalledWith(PID);
    expect(store.announcement()).toBe(
      'Contract.pdf is ready to ask about. Answers now come from project Contracts only.',
    );
  });

  it('shows why a document failed, without offering a retry that would not help', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    await nextPoll([doc({ status: 'failed', errorCode: 'parse_failed' })]);
    expect(chip()).toMatchObject({
      phase: 'failed',
      retryable: false,
      reason: { key: 'projects.document.error.parse_failed' },
    });
  });

  it('fails a chip whose document is gone from the project', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    await nextPoll([]);
    expect(chip()).toMatchObject({ phase: 'failed', reason: { key: 'chat.upload.gone' } });
  });

  it('keeps a failed upload and sends it again on retry', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ code: 'project_file_too_large' }, { status: 413, statusText: 'Too Large' });
    await flushed();
    expect(chip()).toMatchObject({
      phase: 'failed',
      retryable: true,
      reason: { key: 'errors.api.project_file_too_large' },
    });
    store.retry(chip().key);
    expect(chip()).toMatchObject({ phase: 'uploading', reason: null });
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    expect(chip().phase).toBe('reading');
    await nextPoll([doc({ status: 'ready' })]);
  });

  it('refuses a file of the wrong type or size without a request, and cannot retry it', async () => {
    await setup();
    store.add(new File(['x'], 'photo.png'));
    store.add(new File([new Uint8Array(2 * 1024 * 1024)], 'big.pdf'));
    http.expectNone(POST);
    const [wrongType, tooLarge] = store.uploads();
    expect(wrongType).toMatchObject({
      phase: 'failed',
      retryable: false,
      reason: { key: 'projects.detail.upload.typeNotAllowed' },
    });
    expect(tooLarge).toMatchObject({
      phase: 'failed',
      reason: { key: 'projects.detail.upload.tooLarge' },
    });
    store.retry(wrongType!.key);
    http.expectNone(POST);
  });

  it('asks about a taken name and sends the choice with exactly the ids it showed (#314)', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush(
        { code: 'project_document_name_conflict', conflictingDocumentIds: ['d-8', 'd-9'] },
        { status: 409, statusText: 'Conflict' },
      );
    await flushed();
    expect(chip()).toMatchObject({ phase: 'conflict', conflictIds: ['d-8', 'd-9'] });

    store.resolveConflict(chip().key, 'replace');
    expect(chip().phase).toBe('uploading');
    http.expectOne(`${POST}?onNameConflict=replace&replaceIds=d-8,d-9`).flush(
      {
        document: doc(),
        project: project(PID, 'Contracts'),
        outcome: 'replaced',
        replacedDocumentIds: ['d-8'],
        notReplacedDocumentIds: ['d-9'],
      },
      ACCEPTED,
    );
    await flushed();
    expect(chip()).toMatchObject({ phase: 'reading', notReplaced: 1 });
    await nextPoll([doc({ status: 'ready' })]);
  });

  it('keeps both without replace ids', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush(
        { code: 'project_document_name_conflict', conflictingDocumentIds: ['d-8'] },
        { status: 409, statusText: 'Conflict' },
      );
    await flushed();
    store.resolveConflict(chip().key, 'keep');
    http.expectOne(`${POST}?onNameConflict=keep`).flush(
      {
        document: doc({ status: 'ready' }),
        project: project(PID, 'Contracts'),
        outcome: 'added',
      },
      ACCEPTED,
    );
    await flushed();
    expect(chip().phase).toBe('ready');
  });

  it('cancels an upload in flight when its chip is removed', async () => {
    await setup();
    store.add(FILE);
    const req = http.expectOne(POST);
    store.remove(chip().key);
    expect(store.uploads()).toEqual([]);
    expect(req.cancelled).toBe(true);
  });

  it('stops polling for a chip that was removed', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    store.remove(chip().key);
    await vi.advanceTimersByTimeAsync(INTERVAL * 3);
    http.expectNone(`${BASE}/${PID}`);
  });

  it('says so when a status refresh fails, and goes on', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    await vi.advanceTimersByTimeAsync(INTERVAL);
    http.expectOne(`${BASE}/${PID}`).flush('boom', { status: 500, statusText: 'Server Error' });
    await flushed();
    expect(store.refreshFailed()).toBe(true);
    expect(chip().phase).toBe('reading');
    await nextPoll([doc({ status: 'ready' })]);
    expect(store.refreshFailed()).toBe(false);
  });
});
