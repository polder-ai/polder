/**
 * Spec for the composer's project uploads (ChatProjectUploads): the chip's
 * walk from "uploading" with the real share sent through "reading" and
 * "indexing" to "ready" (status polled with fake timers), a duplicate that is
 * ready at once, a failed document, a failed upload that can be retried, a
 * refused file that cannot, the replace-or-keep question for a taken name
 * (#314), cancelling a chip, leaving the user's "Answer from" choice alone when
 * it changed meanwhile (announced instead), a repeated announcement, the page
 * going away (uploads cancelled, pollers stopped), two chips of one project, and
 * no upload without a selected project.
 */

import { HttpEventType, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type { CapabilitiesResponse, Project, ProjectDocument } from '@polder-ai/shared-types';
import { of } from 'rxjs';

import { environment } from '../../environments/environment';
import { i18nText } from '../i18n/i18n-text';
import { CapabilitiesService } from './capabilities.service';
import { ChatProjectUploads } from './chat-project-uploads.service';
import { ChatService } from './chat.service';
import { PROJECT_POLL_INTERVAL_MS } from './project-polling.service';
import { ProjectUploadService } from './project-upload.service';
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

  describe('personal inbox (ADR 0020)', () => {
    const INBOX = '5c4b3a29-1807-4f6e-8d5c-4b3a29180716';
    const PERSONAL: CapabilitiesResponse = {
      projects: { available: true, maxFileSizeMb: 1, allowedExtensions: ['pdf', 'txt'] },
      uploads: { autoTarget: 'personal' },
    } as CapabilitiesResponse;

    it('without a project, finds or creates the inbox first and uploads there', async () => {
      await setup(PERSONAL);
      expect(store.inboxDefault()).toBe(false);
      chosen.set(null);
      expect(store.inboxDefault()).toBe(true);
      store.add(FILE);
      const inbox = http.expectOne(`${BASE}/inbox`);
      expect(inbox.request.method).toBe('POST');
      inbox.flush(
        { project: { ...project(INBOX, 'Inbox'), inbox: true } },
        { status: 201, statusText: 'Created' },
      );
      await flushed();
      expect(chip()).toMatchObject({
        phase: 'uploading',
        projectId: INBOX,
        projectName: 'My inbox',
      });
      http.expectOne(`${BASE}/${INBOX}/documents`).flush(
        {
          document: doc({ projectId: INBOX }),
          project: project(INBOX, 'Inbox'),
          outcome: 'added',
        },
        ACCEPTED,
      );
      await flushed();
      expect(chip().phase).toBe('reading');
      store.remove(chip().key);
    });

    it('is not the default for an administrator, and shows a failed inbox call as a chip', async () => {
      await setup();
      chosen.set(null);
      expect(store.inboxDefault()).toBe(false);
      TestBed.resetTestingModule();
      await setup(PERSONAL);
      chosen.set(null);
      store.add(FILE);
      http.expectOne(`${BASE}/inbox`).flush(null, { status: 503, statusText: 'Unavailable' });
      await flushed();
      expect(chip()).toMatchObject({
        phase: 'failed',
        retryable: false,
        reason: i18nText('chat.upload.inboxFailed'),
      });
      http.expectNone(`${BASE}/${INBOX}/documents`);
    });
  });

  describe('inbox edge cases (#404)', () => {
    const INBOX = '5c4b3a29-1807-4f6e-8d5c-4b3a29180716';
    const PERSONAL: CapabilitiesResponse = {
      projects: { available: true, maxFileSizeMb: 1, allowedExtensions: ['pdf', 'txt'] },
      uploads: { autoTarget: 'personal' },
    } as CapabilitiesResponse;

    it('a file the page refuses does not open or create the inbox', async () => {
      await setup(PERSONAL);
      chosen.set(null);
      store.add(new File(['x'], 'tool.exe'));
      http.expectNone(`${BASE}/inbox`);
      expect(chip()).toMatchObject({
        phase: 'failed',
        retryable: false,
        projectName: 'My inbox',
        inbox: true,
      });
      http.expectNone(`${BASE}/${INBOX}/documents`);
    });

    it('a chosen project that is not in the list yet never falls back to the inbox', async () => {
      await setup(PERSONAL);
      const unknown = '9e8d7c6b-5a49-4382-b1a0-9f8e7d6c5b4a';
      chosen.set(unknown);

      expect(store.target()).toBeNull();
      expect(store.projectPending()).toBe(true);
      expect(store.inboxDefault()).toBe(false);
      store.add(FILE);
      http.expectNone(`${BASE}/inbox`);
      http.expectNone(POST);
      expect(chip()).toMatchObject({
        phase: 'failed',
        retryable: false,
        reason: i18nText('chat.upload.projectPending'),
      });

      // Once the list holds it, the file goes there.
      TestBed.inject(ProjectsService).list().subscribe();
      http.expectOne(BASE).flush({ projects: [project(unknown, 'Late project')] });
      expect(store.projectPending()).toBe(false);
      store.add(FILE);
      http.expectOne(`${BASE}/${unknown}/documents`);
    });

    it('says inbox, not project, in the announcements of a file that goes to the inbox', async () => {
      await setup(PERSONAL);
      chosen.set(null);
      store.add(FILE);
      http
        .expectOne(`${BASE}/inbox`)
        .flush(
          { project: { ...project(INBOX, 'Inbox'), inbox: true } },
          { status: 201, statusText: 'Created' },
        );
      await flushed();
      expect(chip().inbox).toBe(true);
      expect(store.announcement()).toBe('Uploading Contract.pdf to your inbox.');
      http.expectOne(`${BASE}/${INBOX}/documents`).flush(
        {
          document: doc({ projectId: INBOX, status: 'ready' }),
          project: project(INBOX, 'Inbox'),
          outcome: 'added',
        },
        ACCEPTED,
      );
      await flushed();
      expect(chip().phase).toBe('ready');
      expect(store.announcement()).toBe(
        'Contract.pdf is ready in your inbox. To ask about it, choose your inbox under "Answer from".',
      );
    });

    it('knows when the chosen project is the inbox', async () => {
      await setup(PERSONAL);
      chosen.set(INBOX);
      TestBed.inject(ProjectsService).list().subscribe();
      http
        .expectOne(BASE)
        .flush({
          projects: [{ ...project(INBOX, 'Inbox'), inbox: true }, project(PID, 'Contracts')],
        });
      expect(store.targetIsInbox()).toBe(true);
      expect(store.target()).toEqual({ id: INBOX, name: 'My inbox' });
      chosen.set(PID);
      expect(store.targetIsInbox()).toBe(false);
    });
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

  it('leaves a changed "Answer from" alone when the file is ready, and says where the file is', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    // The user picks another project while the file is being read.
    chosen.set(OTHER);
    await nextPoll([doc({ status: 'ready' })]);
    expect(selectProject).not.toHaveBeenCalled();
    expect(chosen()).toBe(OTHER);
    expect(chip().phase).toBe('ready');
    expect(store.announcement()).toBe(
      'Contract.pdf is ready in project Contracts. To ask about it, choose that project under "Answer from".',
    );
  });

  it('says again what it said before: the live region is cleared first', async () => {
    await setup();
    const started = 'Uploading Contract.pdf to project Contracts.';
    store.add(FILE);
    expect(store.announcement()).toBe(started);
    store.add(FILE);
    // Same text: unchanged text is not read out again, so it goes empty first.
    expect(store.announcement()).toBe('');
    await flushed();
    expect(store.announcement()).toBe(started);
    for (const u of store.uploads()) {
      store.remove(u.key);
    }
    // Both uploads were cancelled with their chips.
    expect(http.match(POST).map((r) => r.cancelled)).toEqual([true, true]);
  });

  it('drops the call of an upload that ends at once from its map', async () => {
    await setup();
    vi.spyOn(TestBed.inject(ProjectUploadService), 'send').mockReturnValue(
      of({ kind: 'failed', reason: i18nText('errors.unknown') }),
    );
    store.add(FILE);
    expect(chip().phase).toBe('failed');
    expect((store as unknown as { calls: Map<number, unknown> }).calls.size).toBe(0);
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

  it('cancels uploads and stops the pollers when the page goes away', async () => {
    await setup();
    // One chip is waiting for its document (a poll is on its way), one is still being sent.
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    store.add(new File(['other'], 'Other.pdf'));
    const sending = http.expectOne(POST);
    await vi.advanceTimersByTimeAsync(INTERVAL);
    const poll = http.expectOne(`${BASE}/${PID}`);

    TestBed.resetTestingModule();
    expect(sending.cancelled).toBe(true);

    // The poll that was in flight is not handed on, and nothing is asked afterwards.
    poll.flush({ project: project(PID, 'Contracts'), documents: [doc({ status: 'ready' })] });
    await vi.advanceTimersByTimeAsync(INTERVAL * 5);
    http.expectNone(`${BASE}/${PID}`);
    expect(store.uploads()[0]?.phase).toBe('reading');
  });

  it('does not take a chip that finished during a poll for a vanished document', async () => {
    await setup();
    const second = new File(['other'], 'Other.pdf');
    store.add(FILE);
    http
      .expectOne(POST)
      .flush({ document: doc(), project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    // A poll is on its way (it will not list the second document) ...
    await vi.advanceTimersByTimeAsync(INTERVAL);
    const stale = http.expectOne(`${BASE}/${PID}`);
    // ... when the second chip's upload is answered.
    store.add(second);
    const other = doc({ id: 'd-2', name: 'Other.pdf' });
    http
      .expectOne(POST)
      .flush({ document: other, project: project(PID, 'Contracts'), outcome: 'added' }, ACCEPTED);
    await flushed();
    stale.flush({ project: project(PID, 'Contracts'), documents: [doc({ status: 'parsing' })] });
    await flushed();
    expect(store.uploads().map((u) => u.phase)).toEqual(['reading', 'reading']);

    // The next poll lists both.
    await nextPoll([doc({ status: 'ready' }), { ...other, status: 'ready' }]);
    expect(store.uploads().map((u) => u.phase)).toEqual(['ready', 'ready']);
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
