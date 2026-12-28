/**
 * The files of a normal chat on the chat page (#413), over the real ChatService,
 * ThreadsService, ChatConversationFiles and ProjectsService (HttpTestingController)
 * with a stubbed ApiService:
 *   - the "+" menu puts "Add to this chat (only you)" first, then "Analyze a PDF
 *     (not saved)";
 *   - in a new chat the thread comes first (POST /api/threads, bound without a
 *     reload), then the chat's project, then the upload with its chip;
 *   - Enter while the file is read shows the question with "Reading the file…"
 *     and sends it, with the thread, once the file is ready; Stop, or a file
 *     that failed, puts the question back in the composer;
 *   - deleting a chat whose files cannot be deleted keeps the chat on screen
 *     and says why;
 *   - a chat that comes on screen shows its files, removing one deletes it, and
 *     another chat takes them away;
 *   - a dropped file goes to the chat; a PDF for analysis opens the tool picker
 *     at once and a typed question is still asked.
 * English texts, as the catalog tests run with.
 */

import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { HttpErrorResponse, provideHttpClient } from '@angular/common/http';
import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { By } from '@angular/platform-browser';
import { provideRouter } from '@angular/router';
import { Subject, of, throwError } from 'rxjs';
import type {
  AskRequest,
  CapabilitiesResponse,
  CreateThreadResponse,
  ListThreadsResponse,
  Project,
  ProjectDocument,
  StreamEvent,
  Thread,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';

import { environment } from '../../../environments/environment';
import { ChatInputComponent } from '../../components/chat-input.component';
import { ApiService } from '../../services/api.service';
import { AuthService } from '../../services/auth.service';
import { ConnectivityService } from '../../services/connectivity.service';
import { DocumentToolsService } from '../../services/document-tools.service';
import { HIDDEN_VIEW, type LoginView } from '../../services/login-flow';
import { PROJECT_POLL_INTERVAL_MS } from '../../services/project-polling.service';
import { ThreadsService } from '../../services/threads.service';
import { ChatPageComponent } from './chat.component';

const BASE = `${environment.apiBaseUrl}/api/projects`;
const TID = '0b9a8c7d-6e5f-4a3b-8c2d-1e0f9a8b7c6d';
const OTHER_TID = '5c4b3a29-1807-4f6e-8d5c-4b3a29180716';
const PID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const CONVERSATION = `${BASE}/conversations/${TID}`;
const DOCUMENTS = `${BASE}/${PID}/documents`;
const INTERVAL = 5;

const CHAT_PROJECT: Project = {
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

function thread(id: string, title = 'New chat'): Thread {
  return { id, title, createdAt: 1, updatedAt: 1, messageCount: 0 };
}

const PDF = new File(['%PDF-1.4'], 'Contract.pdf', { type: 'application/pdf' });

describe('ChatPageComponent — files of a chat (#413)', () => {
  let fixture: ComponentFixture<ChatPageComponent>;
  let http: HttpTestingController;
  let matchMediaDescriptor: PropertyDescriptor | undefined;
  let threadAnswer: Subject<CreateThreadResponse>;
  let asked: AskRequest[];
  let api: {
    createThread: ReturnType<typeof vi.fn>;
    getThread: ReturnType<typeof vi.fn>;
    streamChat: ReturnType<typeof vi.fn>;
    deleteThread: ReturnType<typeof vi.fn>;
  };
  let listTools: ReturnType<typeof vi.fn>;

  function root(): HTMLElement {
    return fixture.nativeElement as HTMLElement;
  }

  function q<E extends Element = HTMLElement>(testId: string): E | null {
    return root().querySelector<E>(`[data-testid="${testId}"]`);
  }

  /** The chips of the chat's own files. */
  function chips(): HTMLElement[] {
    return Array.from(root().querySelectorAll<HTMLElement>('[data-testid="chat-file-chips"] li'));
  }

  function chipState(): string {
    return (
      root()
        .querySelector('[data-testid="chat-file-chips"] [data-testid="project-upload-state"]')
        ?.textContent?.trim() ?? ''
    );
  }

  async function flush(): Promise<void> {
    for (let i = 0; i < 3; i++) {
      await new Promise<void>((resolve) => setTimeout(resolve));
      fixture.detectChanges();
    }
  }

  async function render(caps?: CapabilitiesResponse): Promise<void> {
    threadAnswer = new Subject<CreateThreadResponse>();
    asked = [];
    api = {
      createThread: vi.fn(() => threadAnswer.asObservable()),
      getThread: vi.fn((id: string) =>
        of<ThreadDetailResponse>({ thread: thread(id, 'Earlier'), messages: [] }),
      ),
      streamChat: vi.fn((req: AskRequest) => {
        asked.push(req);
        return new Subject<StreamEvent>().asObservable();
      }),
      deleteThread: vi.fn(() => of<void>(undefined)),
    };
    listTools = vi.fn(() => Promise.resolve([]));
    const stub: Partial<ApiService> = {
      getSuggestions: () => of({ topics: [] }),
      getCapabilities: () =>
        of<CapabilitiesResponse>(
          caps ?? {
            projects: { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf', 'txt'] },
          },
        ),
      listThreads: () => of<ListThreadsResponse>({ threads: [] }),
      ...(api as unknown as Partial<ApiService>),
    };
    const auth: Partial<AuthService> = {
      user: signal(null).asReadonly(),
      loading: signal(false).asReadonly(),
      enabled: signal(false).asReadonly(),
      loginView: signal<LoginView>(HIDDEN_VIEW).asReadonly(),
      login: () => undefined,
      logout: () => Promise.resolve(),
      refresh: () => Promise.resolve(null),
    };
    TestBed.configureTestingModule({
      imports: [ChatPageComponent],
      providers: [
        provideRouter([]),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: ApiService, useValue: stub },
        { provide: AuthService, useValue: auth },
        { provide: PROJECT_POLL_INTERVAL_MS, useValue: INTERVAL },
        {
          provide: DocumentToolsService,
          useValue: { listTools, resetCache: () => undefined } as Partial<DocumentToolsService>,
        },
        {
          provide: ConnectivityService,
          useValue: {
            online: signal(true).asReadonly(),
            showOfflineBanner: signal(false).asReadonly(),
            probeOnce: () => Promise.resolve(),
          },
        },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(ChatPageComponent);
    fixture.detectChanges();
    await flush();
    // The project picker loads the list once it shows (only while projects are available).
    for (const req of http.match(BASE)) {
      req.flush({ projects: [] });
    }
    await flush();
  }

  async function openMenu(): Promise<void> {
    q<HTMLButtonElement>('composer-more')!.click();
    await flush();
  }

  /** Each item's label, and its hint after a " | ". */
  function menuTexts(): string[] {
    return Array.from(root().querySelectorAll('[role="menuitem"]')).map((el) => {
      const parts = el.querySelectorAll('.menu-item-text > span');
      return parts.length > 0
        ? Array.from(parts, (part) => part.textContent?.trim() ?? '').join(' | ')
        : (el.textContent?.trim() ?? '');
    });
  }

  function pick(testId: string, file: File): void {
    const input = q<HTMLInputElement>(testId)!;
    Object.defineProperty(input, 'files', { configurable: true, value: [file] });
    input.dispatchEvent(new Event('change'));
  }

  async function ask(question: string): Promise<void> {
    const ta = root().querySelector('textarea')!;
    ta.value = question;
    ta.dispatchEvent(new Event('input'));
    fixture.detectChanges();
    ta.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', cancelable: true }));
    await flush();
  }

  /** Adds PDF in a new chat and answers the thread, the project and the upload: "Reading…". */
  async function addInNewChat(): Promise<void> {
    pick('composer-chat-file-input', PDF);
    await flush();
    threadAnswer.next({ thread: thread(TID) });
    threadAnswer.complete();
    await flush();
    http
      .expectOne({ method: 'POST', url: CONVERSATION })
      .flush({ project: CHAT_PROJECT }, { status: 201, statusText: 'Created' });
    await flush();
    http
      .expectOne(DOCUMENTS)
      .flush(
        { document: doc(), project: CHAT_PROJECT, outcome: 'added' },
        { status: 202, statusText: 'Accepted' },
      );
    await flush();
  }

  async function nextPoll(documents: ProjectDocument[]): Promise<void> {
    await new Promise<void>((resolve) => setTimeout(resolve, INTERVAL * 4));
    http.expectOne(`${BASE}/${PID}`).flush({ project: CHAT_PROJECT, documents });
    await flush();
  }

  function thinking(): string {
    return q('thinking')?.textContent?.replace(/\s+/g, ' ').trim() ?? '';
  }

  beforeEach(() => {
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: (query: string) =>
        ({
          matches: false,
          media: query,
          onchange: null,
          addEventListener: () => undefined,
          removeEventListener: () => undefined,
          addListener: () => undefined,
          removeListener: () => undefined,
          dispatchEvent: () => false,
        }) as unknown as MediaQueryList,
    });
  });

  afterEach(() => {
    // The identity service asks who the user is; this spec does not care.
    http.match(`${environment.apiBaseUrl}/api/whoami`);
    http.verify();
    if (matchMediaDescriptor) {
      Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    } else {
      Reflect.deleteProperty(window, 'matchMedia');
    }
    document.documentElement.removeAttribute('data-theme');
  });

  it('puts "Add to this chat" first in the menu, then "Analyze a PDF (not saved)"', async () => {
    await render();
    await openMenu();
    expect(menuTexts().slice(0, 2)).toEqual([
      'Add to this chat (only you) | Kept with this chat until the chat is deleted',
      'Analyze a PDF (not saved)',
    ]);
  });

  it('keeps the analyze-only menu when projects are not available', async () => {
    await render({});
    expect(q('composer-add-to-chat')).toBeNull();
    expect(q('composer-chat-file-input')).toBeNull();
    await openMenu();
    expect(menuTexts()).toEqual(['Analyze a PDF (not saved)']);
  });

  it('in a new chat makes the thread first, then the chat project, then uploads the file', async () => {
    await render();
    pick('composer-chat-file-input', PDF);
    await flush();
    expect(api.createThread).toHaveBeenCalledWith({ title: 'New chat' });
    expect(chipState()).toBe('Uploading 0%');
    // Nothing goes to the projects routes before the chat has its thread.
    http.expectNone({ method: 'POST', url: CONVERSATION });

    threadAnswer.next({ thread: thread(TID) });
    threadAnswer.complete();
    await flush();
    const threads = TestBed.inject(ThreadsService);
    expect(threads.activeThreadId()).toBe(TID);
    expect(threads.threads().map((t) => t.title)).toEqual(['New chat']);
    // Bound without reloading the (empty) thread.
    expect(api.getThread).not.toHaveBeenCalled();

    http
      .expectOne({ method: 'POST', url: CONVERSATION })
      .flush({ project: CHAT_PROJECT }, { status: 201, statusText: 'Created' });
    await flush();
    http
      .expectOne(DOCUMENTS)
      .flush(
        { document: doc(), project: CHAT_PROJECT, outcome: 'added' },
        { status: 202, statusText: 'Accepted' },
      );
    await flush();
    expect(chipState()).toBe('Reading…');
    expect(q('chat-file-announcer')!.textContent?.trim()).toBe('Adding Contract.pdf to this chat.');
    // The chat's project is no choice under "Answer from".
    const options = Array.from(
      q<HTMLSelectElement>('project-select')?.options ?? [],
      (o) => o.value,
    );
    expect(options).not.toContain(PID);

    await nextPoll([doc({ status: 'ready' })]);
    expect(chipState()).toContain('Ready to ask');
  });

  it('Enter while the file is read shows the question at once and sends it when it is ready', async () => {
    await render();
    await addInNewChat();
    await ask('What does the contract say?');

    expect(root().querySelector('pl-message-list')!.textContent).toContain(
      'What does the contract say?',
    );
    expect(thinking()).toContain('Reading the file…');
    expect(api.streamChat).not.toHaveBeenCalled();
    expect(root().querySelector('textarea')!.value).toBe('');

    await nextPoll([doc({ status: 'ready' })]);
    expect(asked).toEqual([{ question: 'What does the contract say?', threadId: TID }]);
    expect(thinking()).not.toContain('Reading the file…');
  });

  it('a question with picks waits for the file only when the files are picked (#480)', async () => {
    await render();
    await addInNewChat();
    const input = fixture.debugElement.query(By.directive(ChatInputComponent))
      .componentInstance as ChatInputComponent;
    input.submitPicked.emit({ question: 'What is open?', picks: ['jira'] });
    await flush();
    expect(asked).toEqual([{ question: 'What is open?', threadId: TID, picks: ['jira'] }]);

    input.submitPicked.emit({ question: 'What does it say?', picks: ['conversation'] });
    await flush();
    expect(asked).toHaveLength(1);
    await nextPoll([doc({ status: 'ready' })]);
    expect(asked[1]).toEqual({
      question: 'What does it say?',
      threadId: TID,
      picks: ['conversation'],
    });
  });

  it('tells the composer when a question would go to another chat, not when a file is added', async () => {
    await render();
    const input = fixture.debugElement.query(By.directive(ChatInputComponent))
      .componentInstance as ChatInputComponent;
    const before = input.destination();
    await addInNewChat();
    await nextPoll([doc({ status: 'ready' })]);
    expect(input.destination()).toBe(before);
    fixture.componentInstance.chat.clearForNewChat();
    await flush();
    expect(input.destination()).not.toBe(before);
  });

  it('Stop ends the wait: the question goes back into the composer and is never sent', async () => {
    await render();
    await addInNewChat();
    await ask('What does the contract say?');
    q<HTMLButtonElement>('composer-stop')!.click();
    await flush();
    expect(q('thinking')).toBeNull();
    expect(root().querySelector('textarea')!.value).toBe('What does the contract say?');
    expect(root().querySelector('pl-message-list')!.textContent).not.toContain(
      'What does the contract say?',
    );

    await nextPoll([doc({ status: 'ready' })]);
    expect(api.streamChat).not.toHaveBeenCalled();
  });

  it('keeps a chat whose files cannot be deleted on screen, and says why', async () => {
    await render();
    api.deleteThread.mockReturnValue(
      throwError(
        () =>
          new HttpErrorResponse({
            status: 503,
            error: { code: 'project_agent_unavailable', message: 'agent down' },
          }),
      ),
    );
    const threads = TestBed.inject(ThreadsService);
    threads.selectThread(TID);
    await flush();
    http
      .expectOne({ method: 'GET', url: CONVERSATION })
      .flush({ project: CHAT_PROJECT, documents: [doc({ status: 'ready' })] });
    await flush();

    q<HTMLButtonElement>(`delete-btn-${TID}`)!.click();
    await flush();
    q<HTMLButtonElement>(`confirm-yes-${TID}`)!.click();
    await flush();
    expect(api.deleteThread).toHaveBeenCalledWith(TID);
    expect(threads.activeThreadId()).toBe(TID);
    expect(q(`thread-row-${TID}`)).not.toBeNull();
    // Still the same chat, with its file.
    expect(chips()).toHaveLength(1);
    expect(q('thread-delete-notice')!.textContent).toContain(
      'The files of this chat could not be deleted. Try again later.',
    );
  });

  it('announces a removed file in the live region', async () => {
    await render();
    await addInNewChat();
    await nextPoll([doc({ status: 'ready' })]);
    expect(q('chat-file-announcer')!.textContent?.trim()).toBe(
      'Contract.pdf is ready to ask about.',
    );
    root()
      .querySelector<HTMLButtonElement>(
        '[data-testid="chat-file-chips"] [data-testid="project-upload-remove"]',
      )!
      .click();
    await flush();
    expect(q('chat-file-announcer')!.textContent?.trim()).toBe(
      'Contract.pdf removed from this chat.',
    );
    http
      .expectOne({ method: 'DELETE', url: `${DOCUMENTS}/d-1` })
      .flush({ id: 'd-1', project: CHAT_PROJECT });
    await flush();
  });

  it('a file that failed puts the question back in the composer, and the chip says why', async () => {
    await render();
    await addInNewChat();
    await ask('What does the contract say?');

    await nextPoll([doc({ status: 'failed', errorCode: 'no_text' })]);
    expect(api.streamChat).not.toHaveBeenCalled();
    expect(root().querySelector('textarea')!.value).toBe('What does the contract say?');
    expect(root().querySelector('pl-message-list')!.textContent).not.toContain(
      'What does the contract say?',
    );
    expect(
      root().querySelector('[data-testid="chat-file-chips"] [data-testid="project-upload-failed"]')
        ?.textContent,
    ).toContain('Failed:');
  });

  it('shows the files of a chat that comes on screen; removing one deletes it; another chat takes them away', async () => {
    await render();
    TestBed.inject(ThreadsService).selectThread(TID);
    await flush();
    expect(api.getThread).toHaveBeenCalledWith(TID);
    http
      .expectOne({ method: 'GET', url: CONVERSATION })
      .flush({ project: CHAT_PROJECT, documents: [doc({ status: 'ready' })] });
    await flush();
    expect(chips()).toHaveLength(1);
    expect(chipState()).toContain('Ready to ask');

    const remove = root().querySelector<HTMLButtonElement>(
      '[data-testid="chat-file-chips"] [data-testid="project-upload-remove"]',
    )!;
    expect(remove.getAttribute('aria-label')).toBe('Delete Contract.pdf from this chat');
    remove.click();
    await flush();
    // No confirmation: the file is deleted at once.
    http
      .expectOne({ method: 'DELETE', url: `${DOCUMENTS}/d-1` })
      .flush({ id: 'd-1', project: CHAT_PROJECT });
    await flush();
    expect(chips()).toHaveLength(0);

    // Back to a chat with a file, then on to another chat, which has none (404).
    TestBed.inject(ThreadsService).selectThread(OTHER_TID);
    await flush();
    http
      .expectOne({ method: 'GET', url: `${BASE}/conversations/${OTHER_TID}` })
      .flush({ code: 'project_not_found' }, { status: 404, statusText: 'Not Found' });
    await flush();
    expect(chips()).toHaveLength(0);
  });

  it('switching to another chat takes the chips of this one away', async () => {
    await render();
    await addInNewChat();
    expect(chips()).toHaveLength(1);
    TestBed.inject(ThreadsService).selectThread(OTHER_TID);
    await flush();
    expect(chips()).toHaveLength(0);
    http
      .expectOne({ method: 'GET', url: `${BASE}/conversations/${OTHER_TID}` })
      .flush({ code: 'project_not_found' }, { status: 404, statusText: 'Not Found' });
    // A status poll of the previous chat that was already on its way is ignored.
    for (const req of http.match(`${BASE}/${PID}`)) {
      req.flush({ project: CHAT_PROJECT, documents: [doc({ status: 'ready' })] });
    }
    await flush();
    expect(chips()).toHaveLength(0);
  });

  it('takes a dropped file into the chat, not into the document tools', async () => {
    await render();
    const drop = new Event('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(drop, 'dataTransfer', { value: { files: [PDF], types: ['Files'] } });
    root().querySelector('form.composer')!.dispatchEvent(drop);
    await flush();
    expect(api.createThread).toHaveBeenCalledTimes(1);
    expect(fixture.componentInstance.pickerOpen()).toBe(false);
    expect(chips()).toHaveLength(1);
  });

  it('opens the tool picker as soon as a PDF is chosen for analysis, and still asks a typed question', async () => {
    await render();
    await openMenu();
    q<HTMLInputElement>('composer-file-input')!.click = () => undefined;
    q<HTMLButtonElement>('composer-attach')!.click();
    pick('composer-file-input', PDF);
    await flush();
    expect(fixture.componentInstance.pickerOpen()).toBe(true);
    expect(listTools).toHaveBeenCalled();

    fixture.componentInstance.closePicker();
    await flush();
    await ask('And the delivery date?');
    expect(asked).toEqual([{ question: 'And the delivery date?' }]);
    expect(fixture.componentInstance.pickerOpen()).toBe(false);
    expect(api.createThread).not.toHaveBeenCalled();
  });
});
