/**
 * The chat page under roles and permissions, over the real ChatService and
 * CapabilitiesService with a stubbed gateway whose capabilities carry an
 * `access`:
 *   - no `documents`, or documents without local chat (`no_chat`): no
 *     "document tools" menu item, drop-zone or tool picker, and the tool
 *     list is never fetched;
 *   - no local chat: the composer is disabled with the reason;
 *   - a policy 403 on a question: the inline notice, and the question back
 *     in the composer;
 *   - `basis: 'none'`: the blocking notice with "Sign in again".
 * Without an access the page renders as before (see chat.component.spec).
 * Texts are asserted in English, the catalog tests run with.
 */

import type { EnvironmentProviders, Provider } from '@angular/core';
import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { type Observable, Subject, of, throwError } from 'rxjs';
import type {
  AccessDeniedBody,
  CapabilitiesResponse,
  DocumentTool,
  EffectiveAccess,
  ListThreadsResponse,
  StreamEvent,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';

import { AccessDeniedError } from '../../services/access.util';
import { ApiService } from '../../services/api.service';
import { AuthService } from '../../services/auth.service';
import { ConnectivityService } from '../../services/connectivity.service';
import { DocumentToolsService } from '../../services/document-tools.service';
import { HIDDEN_VIEW, type LoginView } from '../../services/login-flow';
import { ChatPageComponent } from './chat.component';

const THEME_STORAGE_KEY = 'polder.theme';

function access(
  features: Partial<EffectiveAccess['features']>,
  extra: Partial<EffectiveAccess> = {},
): EffectiveAccess {
  return {
    basis: 'role',
    roles: [{ id: 'r-fin', label: 'Finance' }],
    sources: ['filesystem'],
    features: { localChat: false, documents: false, ...features },
    unavailable: [],
    ...extra,
  };
}

interface Setup {
  access?: EffectiveAccess;
  stream?: () => Observable<StreamEvent>;
}

describe('ChatPageComponent — roles and permissions', () => {
  let fixture: ComponentFixture<ChatPageComponent>;
  let toolListCalls: number;
  let logins: number;
  let matchMediaDescriptor: PropertyDescriptor | undefined;

  function root(): HTMLElement {
    return fixture.nativeElement as HTMLElement;
  }

  function q<E extends Element = HTMLElement>(testId: string): E | null {
    return root().querySelector<E>(`[data-testid="${testId}"]`);
  }

  async function flush(): Promise<void> {
    for (let i = 0; i < 3; i++) {
      await new Promise<void>((resolve) => setTimeout(resolve));
      fixture.detectChanges();
    }
  }

  function providers(setup: Setup): (Provider | EnvironmentProviders)[] {
    const caps: CapabilitiesResponse = setup.access ? { access: setup.access } : {};
    const api: Partial<ApiService> = {
      getSuggestions: () => of({ topics: [] }),
      getCapabilities: () => of(caps),
      streamChat: setup.stream ?? (() => new Subject<StreamEvent>().asObservable()),
      listThreads: () => of<ListThreadsResponse>({ threads: [] }),
      getThread: () =>
        of<ThreadDetailResponse>({
          thread: { id: 't', title: 't', createdAt: 0, updatedAt: 0, messageCount: 0 },
          messages: [],
        }),
    };
    const documentTools: Partial<DocumentToolsService> = {
      listTools: (): Promise<DocumentTool[]> => {
        toolListCalls += 1;
        return Promise.resolve([]);
      },
      resetCache: () => undefined,
    };
    const auth: Partial<AuthService> = {
      user: signal(null).asReadonly(),
      loading: signal(false).asReadonly(),
      enabled: signal(false).asReadonly(),
      loginView: signal<LoginView>(HIDDEN_VIEW).asReadonly(),
      login: () => void (logins += 1),
      logout: () => Promise.resolve(),
      refresh: () => Promise.resolve(null),
    };
    return [
      provideRouter([]),
      { provide: ApiService, useValue: api },
      {
        provide: ConnectivityService,
        useValue: {
          online: signal(true).asReadonly(),
          showOfflineBanner: signal(false).asReadonly(),
          probeOnce: () => Promise.resolve(),
        },
      },
      { provide: DocumentToolsService, useValue: documentTools },
      { provide: AuthService, useValue: auth },
    ];
  }

  async function render(setup: Setup = {}): Promise<void> {
    TestBed.configureTestingModule({ imports: [ChatPageComponent], providers: providers(setup) });
    fixture = TestBed.createComponent(ChatPageComponent);
    fixture.detectChanges();
    await flush();
  }

  beforeEach(() => {
    toolListCalls = 0;
    logins = 0;
    localStorage.removeItem(THEME_STORAGE_KEY);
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
    if (matchMediaDescriptor) {
      Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    } else {
      Reflect.deleteProperty(window, 'matchMedia');
    }
    localStorage.removeItem(THEME_STORAGE_KEY);
    document.documentElement.removeAttribute('data-theme');
  });

  it('keeps attach and tool picker without roles', async () => {
    await render();

    expect(q('composer-attach')).not.toBeNull();
    expect(root().querySelector('pl-document-tool-picker')).not.toBeNull();
    expect(q('ask-blocked')).toBeNull();
    expect(q('access-blocked-overlay')).toBeNull();
  });

  it('hides attach, drop-zone and tool picker without documents, and never lists the tools', async () => {
    await render({ access: access({ localChat: true }) });

    expect(q('composer-attach')).toBeNull();
    expect(q('composer-file-input')).toBeNull();
    expect(root().querySelector('pl-document-tool-picker')).toBeNull();

    // A file dropped on the composer is ignored.
    const form = root().querySelector('form.composer')!;
    const drop = new Event('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(drop, 'dataTransfer', {
      value: {
        files: [new File(['%PDF'], 'a.pdf', { type: 'application/pdf' })],
        types: ['Files'],
      },
    });
    form.dispatchEvent(drop);
    await flush();
    expect(q('file-attach-pill')).toBeNull();
    expect(root().querySelector('pl-file-attach-pill')).toBeNull();
    expect(toolListCalls).toBe(0);
  });

  it('disables the composer with the reason when the role allows no questions', async () => {
    await render({ access: access({}) });

    expect(q('ask-blocked')?.textContent?.trim()).toBe(
      'Your role does not give access to asking questions. Ask an administrator for access.',
    );
    expect(root().querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
  });

  it('offers no document tools menu item when the role grants documents but no local chat', async () => {
    // What the server sends for such a role: documents off, unavailable for no_chat.
    await render({
      access: access({}, { unavailable: [{ feature: 'documents', reason: 'no_chat' }] }),
    });

    expect(q('ask-blocked')?.textContent?.trim()).toBe(
      'Your role does not give access to asking questions. Document analysis only works together with asking questions. Ask an administrator for access.',
    );
    expect(root().querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    expect(q('composer-attach')).toBeNull();
    expect(q('composer-file-input')).toBeNull();
    expect(root().querySelector('pl-document-tool-picker')).toBeNull();
    expect(toolListCalls).toBe(0);
  });

  it('never offers the document tools menu item on a disabled composer, whatever the access says', async () => {
    await render({ access: access({ documents: true }) });

    expect(q('ask-blocked')).not.toBeNull();
    expect(q('composer-attach')).toBeNull();
    expect(root().querySelector('pl-document-tool-picker')).toBeNull();
    expect(toolListCalls).toBe(0);
  });

  it('shows a policy 403 inline and keeps the question in the composer', async () => {
    const denied: AccessDeniedBody = {
      statusCode: 403,
      code: 'source_not_granted',
      message: 'server text',
      source: 'jira',
    };
    await render({
      access: access({ localChat: true }),
      stream: () => throwError(() => new AccessDeniedError(denied)),
    });
    const textarea = root().querySelector<HTMLTextAreaElement>('textarea')!;
    textarea.value = 'What does the policy say about night shifts?';
    textarea.dispatchEvent(new Event('input'));
    textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }));
    await flush();

    const notice = q('access-notice');
    expect(notice?.getAttribute('role')).toBe('alert');
    expect(notice?.textContent).toContain(
      'Your role does not give access to the source Jira. Ask an administrator for access.',
    );
    expect(textarea.value).toBe('What does the policy say about night shifts?');
    expect(root().querySelectorAll('pl-message').length).toBe(0);

    notice?.querySelector<HTMLButtonElement>('button')?.click();
    fixture.detectChanges();
    expect(q('access-notice')).toBeNull();
    expect(textarea.value).toBe('What does the policy say about night shifts?');
  });

  it('blocks the page for a user without any access, with a way to sign in again', async () => {
    await render({
      access: access({}, { basis: 'none', roles: [], sources: [] }),
    });

    const overlay = q('access-blocked-overlay');
    expect(overlay?.getAttribute('role')).toBe('dialog');
    expect(overlay?.textContent).toContain('You no longer have access to Polder');
    const button = q<HTMLButtonElement>('access-blocked-login');
    expect(button?.textContent?.trim()).toBe('Sign in again');
    expect(document.activeElement).toBe(button);

    button?.click();
    expect(logins).toBe(1);
  });
});
