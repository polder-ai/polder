/**
 * The start screen and the cow on the chat page, over the real ChatService,
 * IncognitoService and SuggestionsService with a stubbed ApiService: where they
 * show and when they go, a picked question that is not sent, no topic question
 * in an incognito chat or a project, both switches for the cow, and a file
 * dropped on the composer while she is there.
 */

import { provideHttpClient } from '@angular/common/http';
import { provideHttpClientTesting } from '@angular/common/http/testing';
import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import type {
  AskRequest,
  CapabilitiesResponse,
  ListThreadsResponse,
  StreamEvent,
  SuggestionsResponse,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';
import { Subject, of } from 'rxjs';

import { ApiService } from '../../services/api.service';
import { AuthService, type SessionUser } from '../../services/auth.service';
import { BrandingService } from '../../services/branding.service';
import { ConnectivityService } from '../../services/connectivity.service';
import { DocumentToolsService } from '../../services/document-tools.service';
import { HIDDEN_VIEW, type LoginView } from '../../services/login-flow';
import { MASCOT_STORAGE_KEY } from '../../services/mascot.service';
import { ChatPageComponent } from './chat.component';

const QUESTION = 'Which documents are about leave?';
const COLORS = {
  light: { accent: '#2a7354', secondary: '#7a5810' },
  dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
};
const PROJECTS: CapabilitiesResponse = {
  projects: { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf', 'txt'] },
  incognito: { available: true, idleMinutes: 30, maxBytes: 1024 },
};

describe('ChatPageComponent, start screen', () => {
  let fixture: ComponentFixture<ChatPageComponent>;
  let asked: AskRequest[];
  let low: boolean;
  let matchMediaDescriptor: PropertyDescriptor | undefined;
  const user = signal<SessionUser | null>(null);

  const root = (): HTMLElement => fixture.nativeElement as HTMLElement;
  const q = <E extends HTMLElement = HTMLElement>(id: string): E | null =>
    root().querySelector<E>(`[data-testid="${id}"]`);
  const textarea = (): HTMLTextAreaElement => root().querySelector('textarea')!;

  async function flush(): Promise<void> {
    for (let i = 0; i < 4; i++) {
      await new Promise<void>((resolve) => setTimeout(resolve));
      fixture.detectChanges();
    }
  }

  async function render(
    options: { mascot?: boolean; caps?: CapabilitiesResponse; topics?: string[] } = {},
  ): Promise<void> {
    const api: Partial<ApiService> = {
      getCapabilities: () => of(options.caps ?? {}),
      getSuggestions: () =>
        of<SuggestionsResponse>({
          topics: (options.topics ?? ['leave']).map((name) => ({ source: 'filesystem', name })),
        }),
      listThreads: () =>
        of<ListThreadsResponse>({
          threads: [{ id: 't-1', title: 'Earlier', createdAt: 0, updatedAt: 0, messageCount: 1 }],
        }),
      getThread: (id: string) =>
        of<ThreadDetailResponse>({
          thread: { id, title: 'Earlier', createdAt: 0, updatedAt: 0, messageCount: 1 },
          messages: [{ id: 'm', threadId: id, role: 'user', createdAt: 0, content: 'Earlier' }],
        }),
      streamChat: (req: AskRequest) => {
        asked.push(req);
        return new Subject<StreamEvent>().asObservable();
      },
      createIncognitoSession: () =>
        of({
          session: {
            id: '11111111-1111-4111-8111-111111111111',
            createdAt: 1,
            idleSecondsLeft: 1800,
            heartbeatSeconds: 30,
            uploads: [],
            totalBytes: 0,
          },
        }),
      endIncognitoSession: () => of(undefined),
    };
    TestBed.configureTestingModule({
      imports: [ChatPageComponent],
      providers: [
        provideRouter([]),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: ApiService, useValue: api },
        {
          provide: ConnectivityService,
          useValue: {
            online: signal(true).asReadonly(),
            showOfflineBanner: signal(false).asReadonly(),
            probeOnce: () => Promise.resolve(),
          },
        },
        { provide: DocumentToolsService, useValue: { listTools: () => Promise.resolve([]) } },
        {
          provide: AuthService,
          useValue: {
            user,
            loading: signal(false),
            enabled: signal(false),
            loginView: signal<LoginView>(HIDDEN_VIEW),
          },
        },
      ],
    });
    TestBed.inject(BrandingService).apply({
      productName: 'Polder AI',
      colors: COLORS,
      mascot: options.mascot ?? true,
    });
    fixture = TestBed.createComponent(ChatPageComponent);
    fixture.detectChanges();
    // The cow's code is a chunk of its own.
    await import('../../components/cow/cow.component');
    await flush();
  }

  beforeEach(() => {
    asked = [];
    low = false;
    user.set(null);
    localStorage.removeItem(MASCOT_STORAGE_KEY);
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: (query: string) => ({
        matches: low && query.includes('max-height'),
        media: query,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
      }),
    });
  });

  afterEach(() => {
    fixture.destroy();
    if (matchMediaDescriptor) Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    else Reflect.deleteProperty(window, 'matchMedia');
    for (const key of [MASCOT_STORAGE_KEY, 'polder.branding', 'polder.theme']) {
      localStorage.removeItem(key);
    }
  });

  it('shows outside every live region, and goes with the first question', async () => {
    await render();
    const start = q('start-screen')!;
    expect(start.closest('[aria-live], [role="log"], [role="status"]')).toBeNull();
    expect(root().querySelector('[role="log"]')).not.toBeNull();

    fixture.componentInstance.onSubmitQuestion('Where is the contract?');
    await flush();
    expect(q('start-screen')).toBeNull();
    expect(root().querySelector('[role="log"]')?.textContent).toContain('Where is the contract?');
  });

  it('puts a picked question in the composer without sending it', async () => {
    await render();
    const question = q('start-question')!;
    const text = question.textContent!.trim();
    expect(text).toContain('leave');
    question.click();
    await flush();
    expect(textarea().value).toBe(text);
    expect(asked).toEqual([]);
    expect(q('cow')?.dataset['pose']).toBe('look');
  });

  it('proposes nothing when nothing is known', async () => {
    await render({ topics: [] });
    expect(q('start-question')).toBeNull();
    expect(q('start-subtitle')?.textContent).toBe('Ask a question about your documents.');
  });

  it('mentions + when it can add a file', async () => {
    await render({ topics: [], caps: PROJECTS });
    expect(q('composer-more')).not.toBeNull();
    expect(q('start-subtitle')?.textContent).toContain('add a file with +');
  });

  it('has no topic question in a chosen project', async () => {
    await render({ caps: PROJECTS });
    expect(q('start-question')).not.toBeNull();
    fixture.componentInstance.chat.selectProject('p-1');
    await flush();
    expect(q('start-question')).toBeNull();
    expect(q('start-subtitle')?.textContent).toContain('in the chosen project');
  });

  it('has no topic question in an incognito chat', async () => {
    await render({ caps: PROJECTS });
    fixture.componentInstance.onIncognitoToggle();
    await flush();
    expect(q('incognito-strip')).not.toBeNull();
    expect(q('start-question')).toBeNull();
    expect(q('start-subtitle')?.textContent).toContain('not saved');
  });

  it('has the cow look at the text field while the user types', async () => {
    await render();
    textarea().value = QUESTION;
    textarea().dispatchEvent(new Event('input', { bubbles: true }));
    await flush();
    expect(q('cow')?.dataset['pose']).toBe('look');
  });

  it('takes the cow away with the first question and when a thread opens', async () => {
    await render();
    expect(q('cow')).not.toBeNull();
    q('start-screen')!.closest('main')!.querySelector('textarea')!.focus();
    root().querySelector<HTMLElement>('.thread-main')!.click();
    await flush();
    expect(fixture.componentInstance.chat.messages()).toHaveLength(1);
    expect(q('cow')).toBeNull();

    q('new-chat-btn')!.click();
    await flush();
    expect(q('cow')).not.toBeNull();
    fixture.componentInstance.onSubmitQuestion(QUESTION);
    fixture.detectChanges();
    // She has no width to cross here (jsdom), so the walk ends at the first frame.
    await vi.waitFor(() => {
      fixture.detectChanges();
      expect(q('cow')).toBeNull();
    });
  });

  it('hides the cow for this browser with a button that stays', async () => {
    await render();
    const toggle = q<HTMLButtonElement>('mascot-toggle')!;
    toggle.click();
    await flush();
    expect(root().querySelector('pl-cow')).toBeNull();
    expect(localStorage.getItem(MASCOT_STORAGE_KEY)).toBe('off');
    expect(q('mascot-toggle')).toBe(toggle);
    expect(toggle.textContent?.trim()).toBe('Show the cow');
    toggle.click();
    await flush();
    expect(q('cow')).not.toBeNull();
  });

  it('has neither cow nor button when the administrator turned her off', async () => {
    await render({ mascot: false });
    expect(q('start-screen')).not.toBeNull();
    expect(root().querySelector('pl-cow')).toBeNull();
    expect(q('mascot-toggle')).toBeNull();
  });

  it('has neither cow nor button in a window that is too low', async () => {
    low = true;
    await render();
    expect(q('start-question')).not.toBeNull();
    expect(root().querySelector('pl-cow')).toBeNull();
    expect(q('mascot-toggle')).toBeNull();
  });

  it('still takes a file dropped on the composer', async () => {
    await render();
    expect(q('cow')).not.toBeNull();
    const files = [new File(['%PDF'], 'lease.pdf', { type: 'application/pdf' })];
    const fire = (type: string): Event => {
      const event = new Event(type, { bubbles: true, cancelable: true });
      Object.defineProperty(event, 'dataTransfer', { value: { files, types: ['Files'] } });
      root().querySelector('form.composer')!.dispatchEvent(event);
      return event;
    };
    expect(fire('dragover').defaultPrevented).toBe(true);
    expect(fire('drop').defaultPrevented).toBe(true);
    await flush();
    expect(fixture.componentInstance.attachedFile()?.name).toBe('lease.pdf');
  });
});
