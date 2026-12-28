/**
 * Unit tests for `ChatPageComponent` state driven by Angular's signal APIs:
 *
 *   - Drawer state: `sidebarOpen` is a `linkedSignal` of the breakpoint
 *     signal, so crossing 800 px closes an open drawer, while a desktop
 *     manual close survives the round trip. The media-query listener goes
 *     away with the page.
 *   - Citation panel layout: from 1100 px the panel gets a column beside
 *     the conversation, narrower it is a modal overlay; the page follows
 *     the breakpoint both ways.
 *   - Citation panel and the conversation: another thread or a new chat
 *     closes the panel, without taking focus from where the user put it
 *     (and moving it to the conversation when it was in the panel); an
 *     answer that extends the conversation leaves the panel open.
 *   - Document-tool jobs: the page polls with an AbortSignal and cancels
 *     the job when its conversation leaves the screen (another thread, a
 *     new chat) or the page goes away, but not when the chat being
 *     answered is saved as a new thread. A finished job renders its
 *     (deferred) result card.
 *
 * Only portable test APIs (describe/it/expect, hand-written stubs, no fake
 * clocks or runner-specific spies), so the file runs under Karma and Vitest
 * alike. `responsive.spec.ts` covers the static per-viewport layout.
 */

import type { EnvironmentProviders, Provider } from '@angular/core';
import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { Subject, of } from 'rxjs';
import type {
  CapabilitiesResponse,
  DocumentExtractResponse,
  DocumentJobStatus,
  DocumentTool,
  DocumentToolResult,
  ListThreadsResponse,
  Snippet,
  StreamEvent,
  ThreadDetailResponse,
  ThreadMessage,
} from '@polder-ai/shared-types';

import { ApiService } from '../../services/api.service';
import { AuthService } from '../../services/auth.service';
import { BrandingService } from '../../services/branding.service';
import { HIDDEN_VIEW, type LoginView } from '../../services/login-flow';
import { ChatService } from '../../services/chat.service';
import { ConnectivityService } from '../../services/connectivity.service';
import { DocumentToolsError, DocumentToolsService } from '../../services/document-tools.service';
import { ThreadsService } from '../../services/threads.service';
import { ChatPageComponent } from './chat.component';

const THEME_STORAGE_KEY = 'polder.theme';
const DRAWER_QUERY = '(max-width: 800px)';

/** The source that the answer in thread t-3 cites. */
const CITED: Snippet = {
  id: 'conf-1',
  source: 'confluence',
  title: 'Onboarding handbook',
  url: 'https://wiki.example.test/pages/1',
  score: 0.9,
  text: 'New hires get a buddy and a checklist.',
  metadata: { page_id: '1', space_key: 'HR' },
};

/** Three saved threads, each one question and answer; t-3's answer cites a source. */
const THREAD_MESSAGES: Readonly<Record<string, ThreadMessage[]>> = {
  't-1': [
    { id: 't1-q', threadId: 't-1', role: 'user', createdAt: 1, content: 'Question 1' },
    { id: 't1-a', threadId: 't-1', role: 'assistant', createdAt: 2, content: 'Answer 1' },
  ],
  't-2': [
    { id: 't2-q', threadId: 't-2', role: 'user', createdAt: 3, content: 'Question 2' },
    { id: 't2-a', threadId: 't-2', role: 'assistant', createdAt: 4, content: 'Answer 2' },
  ],
  't-3': [
    { id: 't3-q', threadId: 't-3', role: 'user', createdAt: 5, content: 'Question 3' },
    {
      id: 't3-a',
      threadId: 't-3',
      role: 'assistant',

      createdAt: 6,
      content: 'Answer 3',
      citations: [{ snippetId: CITED.id, positions: [0] }],
      snippets: [CITED],
    },
  ],
};

const PDF_TOOL: DocumentTool = {
  id: 'pdf-origin',
  label: 'Country of origin',
  description: 'Finds countries of origin and shipment.',
  supportedMime: ['application/pdf'],
  kind: 'deterministic',
  estimatedSeconds: 8,
  extractionVersion: 1,
  result: {
    fields: [
      { key: 'originCountries', label: 'Country of origin', kind: 'countries' },
      { key: 'dispatchCountries', label: 'Country of dispatch', kind: 'countries' },
    ],
  },
};

const PDF_RESULT: DocumentToolResult = {
  toolId: 'pdf-origin',
  bestConfidence: 0.9,
  extractionVersion: 1,
  evidence: [{ page: 1, confidence: 0.9, snippet: 'Country of origin: Germany' }],
  payload: { originCountries: ['DE'], dispatchCountries: ['NL'] },
};

/**
 * Document-tools stand-in with one job that runs until the test finishes
 * it, and that fails like the real poller ("aborted") once the page's
 * AbortSignal fires.
 */
class FakeDocumentTools implements Partial<DocumentToolsService> {
  /** The signal the page handed to `pollJob`. */
  pollSignal: AbortSignal | undefined;
  private resolveJob: ((status: DocumentJobStatus) => void) | undefined;

  listTools = (): Promise<DocumentTool[]> => Promise.resolve([PDF_TOOL]);
  reloadTools = (): Promise<DocumentTool[]> => Promise.resolve([PDF_TOOL]);
  resetCache = (): void => undefined;
  getJob = (): Promise<DocumentJobStatus> => Promise.reject(new Error('polled via pollJob'));
  submit = (): Promise<DocumentExtractResponse> =>
    Promise.resolve({
      jobId: 'job-1',
      toolId: 'pdf-origin',
      status: 'queued',
      position: 0,
      queueSize: 1,
      message: '',
    });
  pollJob = (_jobId: string, signal?: AbortSignal): Promise<DocumentJobStatus> => {
    this.pollSignal = signal;
    return new Promise<DocumentJobStatus>((resolve, reject) => {
      this.resolveJob = resolve;
      signal?.addEventListener('abort', () => reject(new DocumentToolsError(0, 'aborted')), {
        once: true,
      });
    });
  };

  finish(): void {
    this.resolveJob?.({
      jobId: 'job-1',
      toolId: 'pdf-origin',
      status: 'done',
      fileSha256: '',
      fileSizeBytes: 8,
      createdAt: 0,
      startedAt: 0,
      finishedAt: 1,
      queueSeconds: 0,
      runSeconds: 1,
      totalSeconds: 1,
      position: 0,
      queueSize: 0,
      isBusy: false,
      result: PDF_RESULT,
      error: null,
    });
  }
}

interface PageOptions {
  documentTools?: Partial<DocumentToolsService>;
  /** Returned by the next `streamChat` call, so a test can drive a stream. */
  stream?: Subject<StreamEvent>;
  capabilities?: CapabilitiesResponse;
}

/**
 * `matchMedia` stand-in: answers `(max-width: NNNpx)` queries for the
 * current width (every other query never matches, so the theme stays light)
 * and fires `change` listeners whose answer flips when a test resizes.
 */
class FakeViewport {
  private readonly listeners = new Map<(event: Event) => void, string>();

  constructor(private width: number) {}

  install(): void {
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: (query: string) => this.mediaQueryList(query),
    });
  }

  resizeTo(width: number): void {
    const before = new Map(
      [...this.listeners].map(([listener, query]) => [listener, this.matches(query)]),
    );
    this.width = width;
    for (const [listener, query] of [...this.listeners]) {
      if (before.get(listener) !== this.matches(query)) {
        listener(new Event('change'));
      }
    }
  }

  listenerCount(query: string): number {
    return [...this.listeners.values()].filter((q) => q === query).length;
  }

  private matches(query: string): boolean {
    const m = /max-width:\s*(\d+)px/.exec(query);
    return m ? this.width <= Number(m[1]) : false;
  }

  private mediaQueryList(query: string): MediaQueryList {
    const isMatch = (): boolean => this.matches(query);
    return {
      media: query,
      get matches() {
        return isMatch();
      },
      onchange: null,
      addEventListener: (_type: string, listener: (event: Event) => void) =>
        this.listeners.set(listener, query),
      removeEventListener: (_type: string, listener: (event: Event) => void) =>
        this.listeners.delete(listener),
      addListener: () => undefined,
      removeListener: () => undefined,
      dispatchEvent: () => false,
    } as unknown as MediaQueryList;
  }
}

/** Services the page pulls in, stubbed so it boots without HTTP or timers. */
function pageProviders(options: PageOptions = {}): (Provider | EnvironmentProviders)[] {
  const api: Partial<ApiService> = {
    getSuggestions: () => of({ topics: [] }),
    getCapabilities: () => of<CapabilitiesResponse>(options.capabilities ?? {}),
    streamChat: () => (options.stream ?? new Subject<StreamEvent>()).asObservable(),
    listThreads: () => of<ListThreadsResponse>({ threads: [] }),
    getThread: (id: string) =>
      of<ThreadDetailResponse>({
        thread: { id, title: id, createdAt: 0, updatedAt: 0, messageCount: 2 },
        messages: THREAD_MESSAGES[id] ?? [],
      }),
  };
  const connectivity: Partial<ConnectivityService> = {
    online: signal(true).asReadonly(),
    showOfflineBanner: signal(false).asReadonly(),
    probeOnce: () => Promise.resolve(),
  };
  const documentTools: Partial<DocumentToolsService> = {
    listTools: () => Promise.resolve([]),
    reloadTools: () => Promise.resolve([]),
    submit: () => Promise.reject(new Error('no document job in this test')),
    getJob: () => Promise.reject(new Error('no document job in this test')),
    pollJob: () => Promise.reject(new Error('no document job in this test')),
    resetCache: () => undefined,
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
  return [
    provideRouter([]),
    ChatService,
    ThreadsService,
    { provide: ApiService, useValue: api },
    { provide: ConnectivityService, useValue: connectivity },
    { provide: DocumentToolsService, useValue: options.documentTools ?? documentTools },
    { provide: AuthService, useValue: auth },
  ];
}

describe('ChatPageComponent', () => {
  let fixture: ComponentFixture<ChatPageComponent> | undefined;
  let matchMediaDescriptor: PropertyDescriptor | undefined;

  function createPage(viewport: FakeViewport, options: PageOptions = {}): ChatPageComponent {
    viewport.install();
    TestBed.configureTestingModule({
      imports: [ChatPageComponent],
      providers: pageProviders(options),
    });
    fixture = TestBed.createComponent(ChatPageComponent);
    fixture.detectChanges();
    return fixture.componentInstance;
  }

  function root(): HTMLElement {
    return fixture?.nativeElement as HTMLElement;
  }

  /**
   * Render, yield to pending promise callbacks and timers (the job flow) and
   * render again, a few times over. Not `whenStable()`: the job flow's
   * timers are not pending tasks, which is all `whenStable()` waits for.
   */
  async function settle(): Promise<void> {
    for (let turn = 0; turn < 3; turn++) {
      fixture?.detectChanges();
      await new Promise<void>((resolve) => setTimeout(resolve));
    }
    fixture?.detectChanges();
  }

  // The page renders the theme toggle, which reads the persisted theme and
  // writes `data-theme` on <html>: start and end every test from a clean
  // slate, and put the real `matchMedia` back for later spec files.
  function resetThemeState(): void {
    localStorage.removeItem(THEME_STORAGE_KEY);
    document.documentElement.removeAttribute('data-theme');
  }

  beforeEach(() => {
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    resetThemeState();
  });

  afterEach(() => {
    fixture?.destroy();
    fixture = undefined;
    if (matchMediaDescriptor) {
      Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    } else {
      Reflect.deleteProperty(window, 'matchMedia');
    }
    resetThemeState();
  });

  describe('composer', () => {
    it('puts the project picker below the composer, and Stop inside the composer', async () => {
      const page = createPage(new FakeViewport(1200));
      page.chat.submit('What is the onboarding procedure?');
      await settle();

      const input = root().querySelector('pl-chat-input')!;
      const picker = root().querySelector('pl-project-picker')!;
      expect(input.compareDocumentPosition(picker) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(root().querySelector('.cancel-btn')).toBeNull();

      const stop = input.querySelector('[data-testid="composer-stop"]') as HTMLButtonElement;
      expect(stop).not.toBeNull();
      stop.click();
      await settle();
      expect(page.chat.streaming()).toBe(false);
    });
  });

  describe('header', () => {
    it('shows the product name, and follows a rename', async () => {
      createPage(new FakeViewport(1200));
      const title = (): string | undefined =>
        root().querySelector('.header-title')?.textContent?.trim();
      expect(title()).toBe('Polder AI');
      TestBed.inject(BrandingService).apply({
        productName: "Acme O'Neil",
        colors: {
          light: { accent: '#2a7354', secondary: '#7a5810' },
          dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
        },
      });
      await settle();
      expect(title()).toBe("Acme O'Neil");
    });
  });

  describe('drawer state', () => {
    it('closes an open drawer when the viewport widens past the breakpoint', () => {
      const viewport = new FakeViewport(600);
      const page = createPage(viewport);
      page.toggleSidebar();
      expect(page.sidebarOpen()).toBe(true);

      viewport.resizeTo(1200);

      expect(page.sidebarOpen()).toBe(false);
      // Desktop default: the sidebar is simply part of the layout.
      expect(page.effectiveSidebarOpen()).toBe(true);
    });

    it('does not re-open the drawer after a round trip to the desktop layout', () => {
      const viewport = new FakeViewport(600);
      const page = createPage(viewport);
      page.toggleSidebar();

      viewport.resizeTo(1200);
      viewport.resizeTo(600);
      fixture?.detectChanges();

      expect(page.sidebarOpen()).toBe(false);
      expect(page.effectiveSidebarOpen()).toBe(false);
      expect(fixture?.nativeElement.querySelector('[data-testid="sidebar-backdrop"]')).toBeNull();
    });

    it('keeps a desktop manual close across a phone round trip', () => {
      const viewport = new FakeViewport(1200);
      const page = createPage(viewport);
      page.toggleSidebar();
      expect(page.effectiveSidebarOpen()).toBe(false);

      viewport.resizeTo(600);
      expect(page.effectiveSidebarOpen()).toBe(false);
      viewport.resizeTo(1200);

      expect(page.effectiveSidebarOpen()).toBe(false);
    });

    it('stops listening to the breakpoint once the page is destroyed', () => {
      const viewport = new FakeViewport(1200);
      createPage(viewport);
      expect(viewport.listenerCount(DRAWER_QUERY)).toBe(1);

      fixture?.destroy();

      expect(viewport.listenerCount(DRAWER_QUERY)).toBe(0);
    });
  });

  describe('citation panel layout', () => {
    const PANEL_QUERY = '(max-width: 1099px)';

    function main(): HTMLElement {
      return root().querySelector('main.main') as HTMLElement;
    }

    function panelHost(): HTMLElement {
      return root().querySelector('pl-citation-panel') as HTMLElement;
    }

    it('gives the panel a column beside the conversation from 1100 px, under the header', () => {
      createPage(new FakeViewport(1100));

      expect(main().classList.contains('main-panel-column')).toBe(true);
      // Inside the page, after the composer: last in its tab order.
      expect(panelHost().parentElement).toBe(main());
      expect(main().lastElementChild).toBe(panelHost());
      expect(panelHost().classList.contains('panel-column')).toBe(true);
    });

    it('makes the panel a modal overlay below 1100 px, and follows the breakpoint', () => {
      const viewport = new FakeViewport(1099);
      createPage(viewport);
      expect(main().classList.contains('main-panel-column')).toBe(false);
      expect(panelHost().classList.contains('panel-column')).toBe(false);

      viewport.resizeTo(1280);
      fixture?.detectChanges();
      expect(main().classList.contains('main-panel-column')).toBe(true);
      expect(panelHost().classList.contains('panel-column')).toBe(true);

      viewport.resizeTo(390);
      fixture?.detectChanges();
      expect(main().classList.contains('main-panel-column')).toBe(false);
      expect(panelHost().classList.contains('panel-column')).toBe(false);
    });

    it('stops listening to the panel breakpoint once the page is destroyed', () => {
      const viewport = new FakeViewport(1280);
      createPage(viewport);
      expect(viewport.listenerCount(PANEL_QUERY)).toBe(1);

      fixture?.destroy();

      expect(viewport.listenerCount(PANEL_QUERY)).toBe(0);
    });
  });

  describe('citation panel and the conversation', () => {
    async function openThread(id: string): Promise<void> {
      TestBed.inject(ThreadsService).selectThread(id);
      await settle();
    }

    /** Opens t-3 and its cited source in the panel's column (wide screen). */
    async function sourceOpen(options: PageOptions = {}): Promise<ChatPageComponent> {
      const page = createPage(new FakeViewport(1280), options);
      await openThread('t-3');
      page.onCitationClick({ messageId: 't3-a', ref: { id: CITED.id } });
      await settle();
      expect(panelTitle()).toBe('Onboarding handbook');
      return page;
    }

    function panelTitle(): string | null {
      return root().querySelector('pl-citation-panel .snippet-title')?.textContent?.trim() ?? null;
    }

    it('closes the panel when another thread opens', async () => {
      await sourceOpen();

      await openThread('t-1');

      expect(root().querySelector('pl-citation-panel .panel')).toBeNull();
      expect(root().querySelector('[data-testid="citation-panel-live"]')?.textContent?.trim()).toBe(
        '',
      );
    });

    it('closes the panel on "New chat", leaving focus on that button', async () => {
      await sourceOpen();
      const newChat = root().querySelector<HTMLButtonElement>('[data-testid="new-chat-btn"]')!;

      newChat.focus();
      newChat.click();
      await settle();

      expect(root().querySelector('pl-citation-panel .panel')).toBeNull();
      expect(document.activeElement).toBe(newChat);
    });

    it('moves focus to the conversation when it was in the panel that closed', async () => {
      await sourceOpen();
      root().querySelector<HTMLButtonElement>('pl-citation-panel .panel-close')!.focus();

      await openThread('t-1');

      expect(root().querySelector('pl-citation-panel .panel')).toBeNull();
      // Not dropped on the page: the main region, the skip link's target.
      expect(document.activeElement).toBe(root().querySelector('main#pl-main'));
    });

    it('keeps the panel open while an answer extends the conversation', async () => {
      const stream = new Subject<StreamEvent>();
      const page = await sourceOpen({ stream });

      page.chat.submit('Question 4');
      await settle();
      stream.next({ type: 'token', text: 'Answer 4' });
      await settle();

      expect(panelTitle()).toBe('Onboarding handbook');
    });
  });

  it.each([
    ['only while an administrator turned it on', { feedback: { enabled: true } }, true],
    ['not by default', {}, false],
  ] as const)('offers the rating of an answer (#299): %s', async (_name, capabilities, offered) => {
    // Loaded before, so that only the page decides.
    await import('../../components/answer-feedback/answer-feedback.component');
    createPage(new FakeViewport(1200), { capabilities });
    TestBed.inject(ThreadsService).selectThread('t-1');
    await settle();
    await settle();
    expect(root().querySelectorAll('[data-testid="msg-assistant"]')).toHaveLength(1);
    expect(root().querySelectorAll('pl-answer-feedback')).toHaveLength(offered ? 1 : 0);
  });

  describe('document tool jobs', () => {
    /**
     * Attaches a PDF and runs the tool. Resolves once the job is polling,
     * with the job flow's promise wrapped in an object (an async function
     * returning it bare would wait for the whole job).
     */
    async function startJob(page: ChatPageComponent): Promise<{ finished: Promise<void> }> {
      page.onAttachFile(new File(['%PDF-1.4'], 'quote.pdf', { type: 'application/pdf' }));
      await settle();
      const finished = page.onToolPick('pdf-origin');
      await settle();
      return { finished };
    }

    async function openThread(id: string): Promise<void> {
      TestBed.inject(ThreadsService).selectThread(id);
      await settle();
    }

    it('polls the job with an AbortSignal', async () => {
      const documentTools = new FakeDocumentTools();
      const page = createPage(new FakeViewport(1200), { documentTools });

      const job = await startJob(page);

      expect(page.docToolRunning()).toBe(true);
      expect(documentTools.pollSignal?.aborted).toBe(false);
      documentTools.finish();
      await job.finished;
    });

    it('cancels the job when another thread is opened', async () => {
      const documentTools = new FakeDocumentTools();
      const page = createPage(new FakeViewport(1200), { documentTools });
      await openThread('t-1');
      const job = await startJob(page);

      await openThread('t-2');
      await job.finished;

      expect(documentTools.pollSignal?.aborted).toBe(true);
      expect(page.docToolRunning()).toBe(false);
      expect(page.docToolError()).toEqual({ key: 'errors.documents.aborted' });
      expect(root().querySelector('[data-testid="doc-tool-result"]')).toBeNull();
    });

    it('cancels the job on "New chat", also in a chat that was still empty', async () => {
      const documentTools = new FakeDocumentTools();
      const page = createPage(new FakeViewport(1200), { documentTools });
      const job = await startJob(page);

      (root().querySelector('[data-testid="new-chat-btn"]') as HTMLButtonElement).click();
      await job.finished;

      expect(documentTools.pollSignal?.aborted).toBe(true);
      expect(page.docToolRunning()).toBe(false);
    });

    it('cancels the job when the page goes away', async () => {
      const documentTools = new FakeDocumentTools();
      const page = createPage(new FakeViewport(1200), { documentTools });
      const job = await startJob(page);

      fixture?.destroy();
      await job.finished;

      expect(documentTools.pollSignal?.aborted).toBe(true);
    });

    it('keeps the job when the chat being answered is saved as a new thread', async () => {
      const documentTools = new FakeDocumentTools();
      const stream = new Subject<StreamEvent>();
      const page = createPage(new FakeViewport(1200), { documentTools, stream });
      page.chat.submit('What does the quote say?');
      await settle();
      const job = await startJob(page);

      stream.next({
        type: 'done',
        citations: [],
        snippets: [],
        meta: { requestId: 'req-1', durationMs: 10, agentLatencies: {}, fusionLatencyMs: 5 },
        thread: { threadId: 't-new', messageId: 'm-1' },
      });
      stream.complete();
      await settle();
      expect(TestBed.inject(ThreadsService).activeThreadId()).toBe('t-new');
      expect(documentTools.pollSignal?.aborted).toBe(false);

      documentTools.finish();
      await job.finished;
      await settle();

      expect(page.docToolError()).toBeNull();
      // The card follows the tool's result description: country names, not raw codes.
      expect(
        root().querySelector(
          '[data-testid="doc-tool-result"] [data-testid="doc-tool-field-originCountries"] ' +
            '[data-testid="doc-tool-chip"]',
        )?.textContent,
      ).toContain('Germany');
    });
  });
});
