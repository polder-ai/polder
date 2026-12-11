/**
 * Spec for the files of the chat on screen (ChatConversationFiles, #413):
 *   - in a new chat the thread comes first, then the chat's project, then the upload;
 *   - in a chat with a thread the project is found and the file sent to it;
 *   - while the first answer of a new chat streams, the file waits for its thread;
 *   - `whenReady` lets a question through once the file is ready, holds it back when the
 *     file failed, and lets go when the wait is aborted;
 *   - a chat that comes on screen shows its files (404: none), and polls one still read;
 *   - removing a chip deletes the document; a failed delete brings it back;
 *   - another conversation takes the chips away and cancels what is on its way;
 *   - the chat's project never enters the project list (the picker).
 * The gateway is HttpTestingController; ChatService is a stub with signals.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type {
  CapabilitiesResponse,
  EffectiveAccess,
  Project,
  ProjectDocument,
} from '@polder-ai/shared-types';
import { Subject, type Observable, throwError } from 'rxjs';

import { environment } from '../../environments/environment';
import { CURRENT_ACCESS, type CurrentAccess } from './access.util';
import { CapabilitiesService } from './capabilities.service';
import { ChatConversationFiles } from './chat-conversation-files.service';
import { ChatNotReadyError, ChatService } from './chat.service';
import { PROJECT_POLL_INTERVAL_MS } from './project-polling.service';
import { ProjectsService } from './projects.service';

const BASE = `${environment.apiBaseUrl}/api/projects`;
const TID = '0b9a8c7d-6e5f-4a3b-8c2d-1e0f9a8b7c6d';
const PID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const CONVERSATION = `${BASE}/conversations/${TID}`;
const DOCUMENTS = `${BASE}/${PID}/documents`;
const INTERVAL = 500;

const PROJECT: Project = {
  id: PID,
  name: 'Chat',
  createdAt: 1,
  updatedAt: 1,
  documentCount: 1,
  totalBytes: 11,
};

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

const FILE = new File(['hello world'], 'Contract.pdf');
const ACCEPTED = { status: 202, statusText: 'Accepted' };

describe('ChatConversationFiles', () => {
  let files: ChatConversationFiles;
  let http: HttpTestingController;
  let surface: ReturnType<typeof signal<number>>;
  let threadId: ReturnType<typeof signal<string | null>>;
  let streaming: ReturnType<typeof signal<boolean>>;
  let waitingForFiles: ReturnType<typeof signal<boolean>>;
  let useFilesGate: ReturnType<typeof vi.fn>;
  let thread$: Subject<string>;
  let startThread: ReturnType<typeof vi.fn<() => Observable<string>>>;

  async function setup(
    initialThread: string | null = null,
    options: { caps?: CapabilitiesResponse; access?: CurrentAccess } = {},
  ): Promise<void> {
    vi.useFakeTimers();
    surface = signal(0);
    threadId = signal<string | null>(initialThread);
    streaming = signal(false);
    waitingForFiles = signal(false);
    useFilesGate = vi.fn();
    thread$ = new Subject<string>();
    // As ChatService.startThread: the thread is bound before its id comes out.
    startThread = vi.fn(() => thread$.asObservable());
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
        ChatConversationFiles,
        { provide: PROJECT_POLL_INTERVAL_MS, useValue: INTERVAL },
        {
          provide: CapabilitiesService,
          useValue: {
            capabilities: signal<CapabilitiesResponse>(
              options.caps ?? {
                projects: { available: true, maxFileSizeMb: 1, allowedExtensions: ['pdf', 'txt'] },
              },
            ).asReadonly(),
          },
        },
        {
          provide: ChatService,
          useValue: {
            surface: surface.asReadonly(),
            threadId: threadId.asReadonly(),
            streaming: streaming.asReadonly(),
            waitingForFiles: waitingForFiles.asReadonly(),
            incognito: signal(false).asReadonly(),
            startThread,
            useFilesGate,
          },
        },
        { provide: CURRENT_ACCESS, useValue: signal<CurrentAccess>(options.access) },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    files = TestBed.inject(ChatConversationFiles);
    await flushed();
  }

  async function flushed(): Promise<void> {
    TestBed.tick();
    await vi.advanceTimersByTimeAsync(0);
  }

  function makeThread(id = TID): void {
    threadId.set(id);
    thread$.next(id);
    thread$.complete();
  }

  /** Answers the project lookup and the upload; the document is then queued. */
  async function projectAndUpload(document: ProjectDocument = doc()): Promise<void> {
    http.expectOne({ method: 'POST', url: CONVERSATION }).flush({ project: PROJECT });
    await flushed();
    http.expectOne(DOCUMENTS).flush({ document, project: PROJECT, outcome: 'added' }, ACCEPTED);
    await flushed();
  }

  async function nextPoll(documents: ProjectDocument[]): Promise<void> {
    await vi.advanceTimersByTimeAsync(INTERVAL);
    http.expectOne(`${BASE}/${PID}`).flush({ project: PROJECT, documents });
    await flushed();
  }

  function phases(): string[] {
    return files.uploads().map((u) => u.phase);
  }

  afterEach(() => {
    http.verify();
    vi.useRealTimers();
  });

  it('in a new chat makes the thread first, then the chat project, then sends the file', async () => {
    await setup();
    files.add(FILE);
    await flushed();
    expect(startThread).toHaveBeenCalledTimes(1);
    expect(phases()).toEqual(['uploading']);
    expect(files.pending()).toBe(true);
    // Nothing goes to the projects routes before the chat has its thread.
    http.expectNone(CONVERSATION);
    http.expectNone(DOCUMENTS);

    makeThread();
    await flushed();
    await projectAndUpload();
    expect(phases()).toEqual(['reading']);
    expect(files.announcement()).toBe('Adding Contract.pdf to this chat.');

    await nextPoll([doc({ status: 'ready' })]);
    expect(phases()).toEqual(['ready']);
    expect(files.pending()).toBe(false);
    expect(files.announcement()).toBe('Contract.pdf is ready to ask about.');
    // No second lookup of the files when the chat got its thread from the file.
    http.expectNone(CONVERSATION);
  });

  it('in a chat with a thread finds its project and sends the file there', async () => {
    await setup(TID);
    // The chat came on screen: its files are read (none yet).
    http
      .expectOne({ method: 'GET', url: CONVERSATION })
      .flush({ code: 'project_not_found' }, { status: 404, statusText: 'Not Found' });
    files.add(FILE);
    await flushed();
    expect(startThread).not.toHaveBeenCalled();
    await projectAndUpload();
    expect(phases()).toEqual(['reading']);
    // A second file goes straight to the known project.
    files.add(new File(['x'], 'b.txt'));
    await flushed();
    http
      .expectOne(DOCUMENTS)
      .flush(
        { document: doc({ id: 'd-2', name: 'b.txt', status: 'ready' }), project: PROJECT },
        ACCEPTED,
      );
    await flushed();
    expect(phases()).toEqual(['reading', 'ready']);
    await nextPoll([doc({ status: 'ready' })]);
  });

  it('while the first answer of a new chat streams, waits for the thread that answer makes', async () => {
    await setup();
    streaming.set(true);
    await flushed();
    files.add(FILE);
    await flushed();
    expect(startThread).not.toHaveBeenCalled();
    // The answer's `done` binds the chat to its thread.
    threadId.set(TID);
    streaming.set(false);
    await flushed();
    expect(startThread).not.toHaveBeenCalled();
    await projectAndUpload(doc({ status: 'ready' }));
    expect(phases()).toEqual(['ready']);
  });

  it('shows a refused file as failed, without any call', async () => {
    await setup();
    files.add(new File(['x'], 'photo.png'));
    await flushed();
    expect(phases()).toEqual(['failed']);
    expect(files.pending()).toBe(false);
    expect(startThread).not.toHaveBeenCalled();
  });

  it('fails the chip, retryable, when the chat project cannot be made', async () => {
    await setup(TID);
    http.expectOne({ method: 'GET', url: CONVERSATION }).flush(null, {
      status: 404,
      statusText: 'Not Found',
    });
    files.add(FILE);
    await flushed();
    http
      .expectOne({ method: 'POST', url: CONVERSATION })
      .flush({ code: 'thread_not_found' }, { status: 404, statusText: 'Not Found' });
    await flushed();
    const [chip] = files.uploads();
    expect(chip?.phase).toBe('failed');
    expect(chip?.retryable).toBe(true);
    expect(chip?.reason?.key).toBe('errors.api.thread_not_found');

    files.retry(chip!.key);
    await flushed();
    await projectAndUpload(doc({ status: 'ready' }));
    expect(phases()).toEqual(['ready']);
  });

  describe('whenReady (a question waits)', () => {
    it('lets the question through once the file is ready', async () => {
      await setup(TID);
      http.expectOne({ method: 'GET', url: CONVERSATION }).flush(null, {
        status: 404,
        statusText: 'Not Found',
      });
      files.add(FILE);
      await flushed();
      const result = vi.fn();
      void files.whenReady(new AbortController().signal).then(result);
      await projectAndUpload();
      await flushed();
      expect(result).not.toHaveBeenCalled();
      await nextPoll([doc({ status: 'ready' })]);
      expect(result).toHaveBeenCalledWith(true);
    });

    it('holds the question back when the file failed', async () => {
      await setup(TID);
      http.expectOne({ method: 'GET', url: CONVERSATION }).flush(null, {
        status: 404,
        statusText: 'Not Found',
      });
      files.add(FILE);
      await flushed();
      const result = vi.fn();
      void files.whenReady(new AbortController().signal).then(result);
      await projectAndUpload();
      await nextPoll([doc({ status: 'failed', errorCode: 'no_text' })]);
      expect(result).toHaveBeenCalledWith(false);
      expect(files.uploads()[0]?.reason?.key).toBe('projects.document.error.no_text');
    });

    it('lets go when the wait is aborted (Stop, a new chat)', async () => {
      await setup();
      files.add(FILE);
      await flushed();
      const abort = new AbortController();
      const result = vi.fn();
      void files.whenReady(abort.signal).then(result);
      await flushed();
      abort.abort();
      await flushed();
      expect(result).toHaveBeenCalledWith(false);
    });

    it('answers true at once when nothing is on its way, and ignores an earlier failure', async () => {
      await setup();
      files.add(new File(['x'], 'photo.png'));
      const result = vi.fn();
      void files.whenReady(new AbortController().signal).then(result);
      await flushed();
      expect(result).toHaveBeenCalledWith(true);
    });
  });

  describe('a chat that comes on screen', () => {
    it('shows its files, and polls one that is still being read', async () => {
      await setup();
      threadId.set(TID);
      await flushed();
      http.expectOne({ method: 'GET', url: CONVERSATION }).flush({
        project: PROJECT,
        documents: [
          doc({ status: 'ready' }),
          doc({ id: 'd-2', name: 'Scan.pdf', status: 'failed', errorCode: 'no_text' }),
          doc({ id: 'd-3', name: 'Notes.txt', status: 'parsing' }),
        ],
      });
      await flushed();
      expect(files.uploads().map((u) => [u.name, u.phase, u.retryable])).toEqual([
        ['Contract.pdf', 'ready', false],
        ['Scan.pdf', 'failed', false],
        ['Notes.txt', 'reading', false],
      ]);
      await nextPoll([doc({ id: 'd-3', name: 'Notes.txt', status: 'ready' })]);
      expect(phases()).toEqual(['ready', 'failed', 'ready']);
      // The chat's project stays out of the list the picker shows.
      expect(TestBed.inject(ProjectsService).projects()).toEqual([]);
    });

    it('shows none when the chat has no files (404)', async () => {
      await setup();
      threadId.set(TID);
      await flushed();
      http
        .expectOne({ method: 'GET', url: CONVERSATION })
        .flush({ code: 'project_not_found' }, { status: 404, statusText: 'Not Found' });
      await flushed();
      expect(files.uploads()).toEqual([]);
    });
  });

  describe('removing', () => {
    async function withReadyFile(): Promise<number> {
      await setup();
      threadId.set(TID);
      await flushed();
      http
        .expectOne({ method: 'GET', url: CONVERSATION })
        .flush({ project: PROJECT, documents: [doc({ status: 'ready' })] });
      await flushed();
      return files.uploads()[0]!.key;
    }

    it('deletes the document from the chat', async () => {
      const key = await withReadyFile();
      files.remove(key);
      expect(files.uploads()).toEqual([]);
      http
        .expectOne({ method: 'DELETE', url: `${DOCUMENTS}/d-1` })
        .flush({ id: 'd-1', project: PROJECT });
      await flushed();
      expect(files.uploads()).toEqual([]);
      expect(TestBed.inject(ProjectsService).projects()).toEqual([]);
    });

    it('brings the chip back, saying so, when the delete fails', async () => {
      const key = await withReadyFile();
      files.remove(key);
      http
        .expectOne({ method: 'DELETE', url: `${DOCUMENTS}/d-1` })
        .flush({ code: 'internal_error' }, { status: 500, statusText: 'Server Error' });
      await flushed();
      const [chip] = files.uploads();
      expect(chip?.phase).toBe('failed');
      expect(chip?.reason?.key).toBe('chat.upload.notRemoved');
      // Removing it again tries again.
      files.remove(chip!.key);
      http
        .expectOne({ method: 'DELETE', url: `${DOCUMENTS}/d-1` })
        .flush({ id: 'd-1', project: PROJECT });
      await flushed();
      expect(files.uploads()).toEqual([]);
    });

    it('cancels an upload still being sent', async () => {
      await setup(TID);
      http.expectOne({ method: 'GET', url: CONVERSATION }).flush(null, {
        status: 404,
        statusText: 'Not Found',
      });
      files.add(FILE);
      await flushed();
      http.expectOne({ method: 'POST', url: CONVERSATION }).flush({ project: PROJECT });
      await flushed();
      const req = http.expectOne(DOCUMENTS);
      files.remove(files.uploads()[0]!.key);
      expect(req.cancelled).toBe(true);
      expect(files.uploads()).toEqual([]);
    });
  });

  describe('not offered (W3)', () => {
    const NO_DOCUMENTS: EffectiveAccess = {
      basis: 'role',
      roles: [{ id: 'r-1', label: 'Readers' }],
      sources: ['filesystem'],
      features: { localChat: true, documents: false },
      unavailable: [],
    };

    it('reads no files of a chat while projects are not available', async () => {
      await setup(null, { caps: {} });
      threadId.set(TID);
      await flushed();
      http.expectNone(CONVERSATION);
      expect(files.offered()).toBe(false);
      files.add(FILE);
      expect(files.uploads()).toEqual([]);
    });

    it('reads no files of a chat without the documents feature', async () => {
      await setup(null, { access: NO_DOCUMENTS });
      threadId.set(TID);
      await flushed();
      http.expectNone(CONVERSATION);
      expect(files.offered()).toBe(false);
    });
  });

  it('keeps the thread call going when the conversation goes, so its empty thread is deleted (W5)', async () => {
    await setup();
    files.add(FILE);
    await flushed();
    surface.set(1);
    await flushed();
    expect(files.uploads()).toEqual([]);
    // Not unsubscribed: ChatService.startThread sees the answer and deletes the thread.
    expect(thread$.observed).toBe(true);
    thread$.next(TID);
    thread$.complete();
    await flushed();
    http.expectNone(CONVERSATION);
    expect(files.uploads()).toEqual([]);
  });

  it('says the chat is not loaded, retryable, when a chosen thread did not load (W6)', async () => {
    await setup();
    startThread.mockReturnValueOnce(throwError(() => new ChatNotReadyError()));
    files.add(FILE);
    await flushed();
    const [chip] = files.uploads();
    expect(chip?.phase).toBe('failed');
    expect(chip?.retryable).toBe(true);
    expect(chip?.reason?.key).toBe('chat.upload.chatNotReady');
  });

  it('goes on when a question starts waiting during the first answer (W7)', async () => {
    await setup();
    streaming.set(true);
    await flushed();
    files.add(FILE);
    await flushed();
    expect(startThread).not.toHaveBeenCalled();
    // Only the waiting flag changes: the store must notice it by itself.
    waitingForFiles.set(true);
    await flushed();
    expect(startThread).toHaveBeenCalledTimes(1);
  });

  it('registers its gate with ChatService while a file is on its way, and unregisters (W8)', async () => {
    await setup();
    const provider = useFilesGate.mock.calls[0]![0] as () => unknown;
    expect(provider()).toBeUndefined();
    files.add(FILE);
    await flushed();
    expect(typeof provider()).toBe('function');
    TestBed.resetTestingModule();
    expect(useFilesGate).toHaveBeenLastCalledWith(null);
    // The module is gone: nothing is left to verify.
    http = { verify: () => undefined } as unknown as HttpTestingController;
  });

  it('says a full chat is full, not a project (W9)', async () => {
    await setup(TID);
    http.expectOne({ method: 'GET', url: CONVERSATION }).flush(null, {
      status: 404,
      statusText: 'Not Found',
    });
    files.add(FILE);
    await flushed();
    http.expectOne({ method: 'POST', url: CONVERSATION }).flush({ project: PROJECT });
    await flushed();
    http
      .expectOne(DOCUMENTS)
      .flush(
        { code: 'project_document_limit_reached', message: 'x' },
        { status: 409, statusText: 'Conflict' },
      );
    await flushed();
    expect(files.uploads()[0]?.reason?.key).toBe('chat.upload.error.documentLimit');
  });

  it('announces a removed file instead of leaving "ready" in the live region (W10)', async () => {
    await setup();
    threadId.set(TID);
    await flushed();
    http
      .expectOne({ method: 'GET', url: CONVERSATION })
      .flush({ project: PROJECT, documents: [doc({ status: 'ready' })] });
    await flushed();
    files.remove(files.uploads()[0]!.key);
    expect(files.announcement()).toBe('Contract.pdf removed from this chat.');
    http
      .expectOne({ method: 'DELETE', url: `${DOCUMENTS}/d-1` })
      .flush({ id: 'd-1', project: PROJECT });
    await flushed();
  });

  it('another conversation takes the chips away and cancels what is on its way', async () => {
    await setup();
    files.add(FILE);
    await flushed();
    const result = vi.fn();
    void files.whenReady(new AbortController().signal).then(result);
    surface.set(1);
    await flushed();
    expect(files.uploads()).toEqual([]);
    expect(result).toHaveBeenCalledWith(false);
    // The thread that comes back late is not used.
    thread$.next(TID);
    await flushed();
    http.expectNone(CONVERSATION);

    // The next chat shows its own files.
    threadId.set('5c4b3a29-1807-4f6e-8d5c-4b3a29180716');
    await flushed();
    http
      .expectOne({
        method: 'GET',
        url: `${BASE}/conversations/5c4b3a29-1807-4f6e-8d5c-4b3a29180716`,
      })
      .flush({ project: PROJECT, documents: [doc({ status: 'ready' })] });
    await flushed();
    expect(phases()).toEqual(['ready']);

    // Switching threads (the surface changes) takes them away again.
    surface.set(2);
    threadId.set(null);
    await flushed();
    expect(files.uploads()).toEqual([]);
  });
});
