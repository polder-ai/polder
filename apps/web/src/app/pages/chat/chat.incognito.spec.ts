/**
 * The incognito chat on the chat page (#252, follow-up #385), over the real
 * ChatService, IncognitoService and CapabilitiesService with a stubbed ApiService:
 *   - the header toggle and the sidebar button exist only while the capabilities
 *     offer incognito chats;
 *   - while a session is being created the toggle, the sidebar button and the
 *     composer are disabled, and no question goes out;
 *   - an open session shows the strip, presses the toggle, switches the composer to
 *     its incognito look, and sends the question to the session's own route;
 *   - leaving from the strip or the toggle ends the session at once when it holds
 *     nothing, and asks first when it holds a question;
 *   - a session that cannot be created leaves the composer usable and says why.
 * English texts, as the catalog tests run with.
 */

import { HttpErrorResponse, provideHttpClient } from '@angular/common/http';
import { provideHttpClientTesting } from '@angular/common/http/testing';
import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { Subject, of } from 'rxjs';
import type {
  CapabilitiesResponse,
  IncognitoAskRequest,
  IncognitoSession,
  IncognitoSessionResponse,
  ListThreadsResponse,
  StreamEvent,
} from '@polder-ai/shared-types';

import { ApiService } from '../../services/api.service';
import { AuthService } from '../../services/auth.service';
import { ChatService } from '../../services/chat.service';
import { ConnectivityService } from '../../services/connectivity.service';
import { DocumentToolsService } from '../../services/document-tools.service';
import { HIDDEN_VIEW, type LoginView } from '../../services/login-flow';
import { ChatPageComponent } from './chat.component';

const SID = '11111111-1111-4111-8111-111111111111';

const SESSION: IncognitoSession = {
  id: SID,
  createdAt: 1,
  idleSecondsLeft: 1800,
  heartbeatSeconds: 30,
  uploads: [],
  totalBytes: 0,
};

const OFFERED: CapabilitiesResponse = {
  incognito: { available: true, idleMinutes: 30, maxBytes: 1024 },
};

describe('ChatPageComponent — incognito chat (#385)', () => {
  let fixture: ComponentFixture<ChatPageComponent>;
  let created: Subject<IncognitoSessionResponse>;
  let createCalls: number;
  let ended: string[];
  let normalQuestions: number;
  let incognitoQuestions: { sid: string; body: IncognitoAskRequest }[];
  let matchMediaDescriptor: PropertyDescriptor | undefined;

  function root(): HTMLElement {
    return fixture.nativeElement as HTMLElement;
  }

  function q<E extends Element = HTMLElement>(testId: string): E | null {
    return root().querySelector<E>(`[data-testid="${testId}"]`);
  }

  function textarea(): HTMLTextAreaElement {
    return root().querySelector<HTMLTextAreaElement>('textarea')!;
  }

  async function flush(): Promise<void> {
    for (let i = 0; i < 3; i++) {
      await new Promise<void>((resolve) => setTimeout(resolve));
      fixture.detectChanges();
    }
  }

  async function render(caps: CapabilitiesResponse = OFFERED): Promise<void> {
    const stub: Partial<ApiService> = {
      getSuggestions: () => of({ topics: [] }),
      getCapabilities: () => of(caps),
      listThreads: () => of<ListThreadsResponse>({ threads: [] }),
      streamChat: () => {
        normalQuestions += 1;
        return new Subject<StreamEvent>().asObservable();
      },
      streamIncognitoChat: (sid: string, body: IncognitoAskRequest) => {
        incognitoQuestions.push({ sid, body });
        return new Subject<StreamEvent>().asObservable();
      },
      createIncognitoSession: () => {
        createCalls += 1;
        return created.asObservable();
      },
      endIncognitoSession: (sid: string) => {
        ended.push(sid);
        return of(undefined);
      },
      incognitoHeartbeat: () => of({ session: SESSION }),
      incognitoEndBeaconUrl: (sid: string) => `/api/incognito/sessions/${sid}/end`,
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
        {
          provide: DocumentToolsService,
          useValue: {
            listTools: () => Promise.resolve([]),
            resetCache: () => undefined,
          } as Partial<DocumentToolsService>,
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
    fixture = TestBed.createComponent(ChatPageComponent);
    fixture.detectChanges();
    await flush();
  }

  /** Opens a session through the header toggle. */
  async function startViaToggle(): Promise<void> {
    q<HTMLButtonElement>('incognito-toggle')!.click();
    await flush();
    created.next({ session: SESSION });
    created.complete();
    await flush();
  }

  beforeEach(() => {
    created = new Subject<IncognitoSessionResponse>();
    createCalls = 0;
    ended = [];
    normalQuestions = 0;
    incognitoQuestions = [];
    // A wide screen, so the page lays out the way the header toggle is meant for.
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: (query: string) => ({
        matches: false,
        media: query,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        addListener: () => undefined,
        removeListener: () => undefined,
        dispatchEvent: () => false,
        onchange: null,
      }),
    });
  });

  afterEach(() => {
    fixture?.destroy();
    if (matchMediaDescriptor) {
      Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    } else {
      Reflect.deleteProperty(window, 'matchMedia');
    }
  });

  it('offers neither the toggle nor the sidebar button without the capability', async () => {
    await render({});
    expect(q('incognito-toggle')).toBeNull();
    expect(q('new-incognito-btn')).toBeNull();
    expect(q('incognito-strip')).toBeNull();
  });

  it('offers the toggle, unpressed, and the sidebar button while no session is open', async () => {
    await render();
    const toggle = q<HTMLButtonElement>('incognito-toggle')!;
    expect(toggle.textContent?.trim()).toBe('Incognito chat');
    expect(toggle.getAttribute('aria-pressed')).toBe('false');
    expect(toggle.disabled).toBe(false);
    expect(q<HTMLButtonElement>('new-incognito-btn')!.textContent?.trim()).toBe(
      'New incognito chat',
    );
    expect(q('incognito-strip')).toBeNull();
    expect(textarea().disabled).toBe(false);
  });

  describe('while the session is being created', () => {
    it('disables the toggle, the sidebar button and the composer, and sends nothing', async () => {
      await render();
      q<HTMLButtonElement>('incognito-toggle')!.click();
      await flush();

      expect(createCalls).toBe(1);
      expect(q<HTMLButtonElement>('incognito-toggle')!.disabled).toBe(true);
      expect(q<HTMLButtonElement>('new-incognito-btn')!.disabled).toBe(true);
      expect(textarea().disabled).toBe(true);
      expect(textarea().getAttribute('aria-disabled')).toBe('true');
      expect(q('incognito-strip')).toBeNull();

      // Even a call that bypasses the disabled box must not reach a saved chat.
      TestBed.inject(ChatService).submit('Is this saved?');
      await flush();
      expect(normalQuestions).toBe(0);
      expect(incognitoQuestions).toEqual([]);
    });

    it('starts only one session, however often the sidebar button is pressed', async () => {
      await render();
      const button = q<HTMLButtonElement>('new-incognito-btn')!;
      button.click();
      await flush();
      button.click();
      q<HTMLButtonElement>('incognito-toggle')!.click();
      await flush();
      expect(createCalls).toBe(1);
    });

    it('enables the composer again once the session exists', async () => {
      await render();
      await startViaToggle();
      expect(textarea().disabled).toBe(false);
      expect(q<HTMLButtonElement>('incognito-toggle')!.disabled).toBe(false);
    });

    it('enables the composer again and says why when the session cannot be created', async () => {
      await render();
      q<HTMLButtonElement>('incognito-toggle')!.click();
      await flush();
      created.error(
        new HttpErrorResponse({
          status: 409,
          error: { statusCode: 409, code: 'incognito_session_limit_reached', message: 'full' },
        }),
      );
      await flush();

      expect(textarea().disabled).toBe(false);
      expect(q<HTMLButtonElement>('incognito-toggle')!.disabled).toBe(false);
      expect(q('incognito-strip')).toBeNull();
      expect(q('incognito-notice')?.textContent).toContain('Too many incognito chats');
    });

    it('says a start is already on its way when another tab started one at the same moment', async () => {
      await render();
      q<HTMLButtonElement>('incognito-toggle')!.click();
      await flush();
      created.error(
        new HttpErrorResponse({
          status: 409,
          error: { statusCode: 409, code: 'incognito_session_starting', message: 'busy' },
        }),
      );
      await flush();

      expect(q<HTMLButtonElement>('incognito-toggle')!.disabled).toBe(false);
      expect(q('incognito-notice')?.textContent).toContain('already starting');
    });
  });

  describe('with a session open', () => {
    it('shows the strip, presses the toggle and gives the composer its incognito look', async () => {
      await render();
      await startViaToggle();

      expect(q('incognito-strip')?.textContent).toContain('Incognito: not saved.');
      expect(q('incognito-leave')?.textContent?.trim()).toBe('Leave');
      expect(q('incognito-toggle')!.getAttribute('aria-pressed')).toBe('true');
      expect(textarea().getAttribute('placeholder')).toBe('Ask privately…');
      expect(root().querySelector('.composer-incognito')).not.toBeNull();
      expect(q('incognito-projects-off')).not.toBeNull();
    });

    it('opens it from the sidebar button too', async () => {
      await render();
      q<HTMLButtonElement>('new-incognito-btn')!.click();
      await flush();
      created.next({ session: SESSION });
      created.complete();
      await flush();

      expect(q('incognito-strip')).not.toBeNull();
      expect(createCalls).toBe(1);
    });

    it('sends a question to the session route only, and keeps it out of the saved chat', async () => {
      await render();
      await startViaToggle();
      TestBed.inject(ChatService).submit('What is in my file?');
      await flush();

      expect(normalQuestions).toBe(0);
      expect(incognitoQuestions).toEqual([{ sid: SID, body: { question: 'What is in my file?' } }]);
    });

    it.each(['incognito-leave', 'incognito-toggle'])(
      'leaves at once through %s while it holds nothing, and ends the session',
      async (control) => {
        await render();
        await startViaToggle();
        q<HTMLButtonElement>(control)!.click();
        await flush();

        expect(ended).toEqual([SID]);
        expect(q('incognito-strip')).toBeNull();
        expect(q('incognito-toggle')!.getAttribute('aria-pressed')).toBe('false');
        expect(textarea().getAttribute('placeholder')).not.toBe('Ask privately…');
      },
    );

    it('asks before leaving a chat that holds a question; No keeps it, Yes ends it', async () => {
      await render();
      await startViaToggle();
      TestBed.inject(ChatService).submit('What is in my file?');
      await flush();

      q<HTMLButtonElement>('incognito-leave')!.click();
      await flush();
      const dialog = q('incognito-leave-confirm')!;
      expect(dialog.querySelector('.title')?.textContent?.trim()).toBe(
        'Leave this incognito chat?',
      );
      expect(ended).toEqual([]);

      dialog.querySelector<HTMLButtonElement>('.btn-cancel')!.click();
      await flush();
      expect(q('incognito-strip')).not.toBeNull();
      expect(q('incognito-leave-confirm')!.querySelector('.dialog')).toBeNull();
      expect(ended).toEqual([]);

      q<HTMLButtonElement>('incognito-leave')!.click();
      await flush();
      q('incognito-leave-confirm')!.querySelector<HTMLButtonElement>('.btn-confirm')!.click();
      await flush();
      expect(ended).toEqual([SID]);
      expect(q('incognito-strip')).toBeNull();
    });
  });
});
