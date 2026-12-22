/**
 * Responsive layout test for `ChatPageComponent`.
 *
 * Drives `window.matchMedia` to simulate viewports at 600 px, 800 px, and
 * 1200 px and asserts that the drawer-toggle behaviour is correct:
 *
 *   - 600 px / 800 px (mobile): sidebar closed by default; hamburger opens it;
 *     Escape closes it; backdrop is rendered when open.
 *   - 1200 px (desktop): sidebar visible by default; hamburger toggles a
 *     manual-closed state that persists.
 *   - Compact header: the actions keep their DOM (focus) order and the
 *     icon-only controls stay named. The layout itself is pure CSS and is
 *     checked with screenshots, not here.
 *
 * The component pulls in services that hit the network — we stub them at the
 * provider level so the test boots without HTTP, and any `fetch()` that still
 * slips through fails the test. Visual rendering is asserted via the
 * `effectiveSidebarOpen()` signal + DOM probes.
 */

import { ComponentFixture, TestBed } from '@angular/core/testing';
import { Subject, of } from 'rxjs';
import { signal } from '@angular/core';
import type { MockInstance, Mocked } from 'vitest';
import type {
  CapabilitiesResponse,
  ListThreadsResponse,
  StreamEvent,
  SuggestionsResponse,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';

import { ApiService } from '../../services/api.service';
import { AuthService } from '../../services/auth.service';
import { HIDDEN_VIEW, type LoginView, manualView } from '../../services/login-flow';
import { ChatService } from '../../services/chat.service';
import { BrandingService } from '../../services/branding.service';
import { ConnectivityService } from '../../services/connectivity.service';
import { DocumentToolsService } from '../../services/document-tools.service';
import { ThreadsService } from '../../services/threads.service';
import { ChatPageComponent } from './chat.component';

const THEME_STORAGE_KEY = 'polder.theme';

function setMatchMedia(width: number): void {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (query: string) => {
      // Only answers `(max-width: NNN px)` queries; anything else (e.g.
      // `prefers-color-scheme` from ThemeService) does not match, so the
      // stub never flips the page into dark mode as a side effect.
      const m = /max-width:\s*(\d+)px/.exec(query);
      return {
        matches: m ? width <= Number(m[1]) : false,
        media: query,
        onchange: null,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        addListener: () => undefined,
        removeListener: () => undefined,
        dispatchEvent: () => false,
      } as unknown as MediaQueryList;
    },
  });
}

describe('ChatPageComponent responsive behaviour', () => {
  let fixture: ComponentFixture<ChatPageComponent>;

  function setup(opts: { authEnabled?: boolean } = {}): ChatPageComponent {
    const apiSpy: Mocked<
      Pick<
        ApiService,
        | 'streamChat'
        | 'getCapabilities'
        | 'getSuggestions'
        | 'health'
        | 'ask'
        | 'listThreads'
        | 'getThread'
        | 'createThread'
        | 'renameThread'
        | 'deleteThread'
      >
    > = {
      streamChat: vi.fn(),
      getCapabilities: vi.fn(),
      getSuggestions: vi.fn(),
      health: vi.fn(),
      ask: vi.fn(),
      listThreads: vi.fn(),
      getThread: vi.fn(),
      createThread: vi.fn(),
      renameThread: vi.fn(),
      deleteThread: vi.fn(),
    };
    apiSpy.getCapabilities.mockReturnValue(of<CapabilitiesResponse>({}));
    apiSpy.getSuggestions.mockReturnValue(of<SuggestionsResponse>({ topics: [] }));
    apiSpy.streamChat.mockReturnValue(new Subject<StreamEvent>().asObservable());
    apiSpy.listThreads.mockReturnValue(of<ListThreadsResponse>({ threads: [] }));
    apiSpy.getThread.mockReturnValue(
      of<ThreadDetailResponse>({
        thread: { id: 'x', title: 'x', createdAt: 0, updatedAt: 0, messageCount: 0 },
        messages: [],
      }),
    );
    apiSpy.health.mockReturnValue(
      of({
        status: 'ok' as const,
        service: 'polder-api',
        version: '0.0.1',
        uptimeSeconds: 0,
      }),
    );

    // Stub connectivity to keep the test offline.
    const connectivityStub = {
      online: signal(true).asReadonly(),
      showOfflineBanner: signal(false).asReadonly(),
      probeOnce: () => Promise.resolve(),
    };
    // Stub the document-tools service so the chat page boots
    // offline. The responsive tests don't exercise the upload flow.
    const documentToolsStub = {
      listTools: () => Promise.resolve([]),
      reloadTools: () => Promise.resolve([]),
      submit: () => Promise.reject(new Error('unused in responsive tests')),
      getJob: () => Promise.reject(new Error('unused in responsive tests')),
      pollJob: () => Promise.reject(new Error('unused in responsive tests')),
      resetCache: () => undefined,
    };
    // Stub AuthService so the login-required overlay boots without
    // HttpClient.
    const authStub = {
      user: signal(null).asReadonly(),
      loading: signal(false).asReadonly(),
      authorized: signal(true).asReadonly(),
      enabled: signal(opts.authEnabled ?? false).asReadonly(),
      loginView: signal<LoginView>(
        opts.authEnabled ? manualView('required') : HIDDEN_VIEW,
      ).asReadonly(),
      login: () => undefined,
      logout: () => Promise.resolve(),
      refresh: () => Promise.resolve(),
    };

    TestBed.configureTestingModule({
      imports: [ChatPageComponent],
      providers: [
        { provide: ApiService, useValue: apiSpy },
        ChatService,
        ThreadsService,
        { provide: ConnectivityService, useValue: connectivityStub },
        { provide: DocumentToolsService, useValue: documentToolsStub },
        { provide: AuthService, useValue: authStub },
      ],
    });
    fixture = TestBed.createComponent(ChatPageComponent);
    fixture.detectChanges();
    return fixture.componentInstance;
  }

  // The page renders the theme toggle, so ThemeService reads the persisted
  // theme and writes `data-theme` on <html>. Start and end every test from a
  // clean slate, and put the real `matchMedia` back so later specs never see
  // this file's stub.
  let matchMediaDescriptor: PropertyDescriptor | undefined;
  // Under jsdom a real fetch() goes to localhost:3000, where a developer's
  // gateway may be running. Nothing in these tests may reach it.
  let fetchSpy: MockInstance<typeof fetch>;

  function resetThemeState(): void {
    localStorage.removeItem(THEME_STORAGE_KEY);
    document.documentElement.removeAttribute('data-theme');
  }

  beforeEach(() => {
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    resetThemeState();
    fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockRejectedValue(new Error('responsive spec must stay off the network'));
  });

  afterEach(() => {
    fixture?.destroy();
    if (matchMediaDescriptor) {
      Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    } else {
      Reflect.deleteProperty(window, 'matchMedia');
    }
    resetThemeState();
    const urls = fetchSpy.mock.calls.map(([input]) =>
      typeof input === 'string' || input instanceof URL ? String(input) : input.url,
    );
    fetchSpy.mockRestore();
    expect(urls).toEqual([]);
  });

  it('600 px viewport: sidebar closed by default, hamburger opens drawer', () => {
    setMatchMedia(600);
    const cmp = setup();
    expect(cmp.effectiveSidebarOpen()).toBe(false);
    cmp.toggleSidebar();
    fixture.detectChanges();
    expect(cmp.sidebarOpen()).toBe(true);
    expect(cmp.effectiveSidebarOpen()).toBe(true);
    expect(fixture.nativeElement.querySelector('[data-testid="sidebar-backdrop"]')).toBeTruthy();
  });

  it('800 px viewport (boundary): treated as mobile drawer', () => {
    setMatchMedia(800);
    const cmp = setup();
    expect(cmp.effectiveSidebarOpen()).toBe(false);
    cmp.toggleSidebar();
    expect(cmp.sidebarOpen()).toBe(true);
  });

  it('1200 px viewport: sidebar visible by default, no backdrop', () => {
    setMatchMedia(1200);
    const cmp = setup();
    expect(cmp.effectiveSidebarOpen()).toBe(true);
    expect(fixture.nativeElement.querySelector('[data-testid="sidebar-backdrop"]')).toBeNull();
  });

  it('desktop manual-close persists across re-renders', () => {
    setMatchMedia(1200);
    const cmp = setup();
    cmp.toggleSidebar(); // user explicitly closes
    fixture.detectChanges();
    expect(cmp.effectiveSidebarOpen()).toBe(false);
    fixture.detectChanges();
    expect(cmp.effectiveSidebarOpen()).toBe(false);
  });

  it('Escape key closes the mobile drawer', () => {
    setMatchMedia(600);
    const cmp = setup();
    cmp.toggleSidebar();
    expect(cmp.sidebarOpen()).toBe(true);
    cmp.onEscape();
    expect(cmp.sidebarOpen()).toBe(false);
  });

  it('mobile drawer takes keyboard focus while open and hands it back on close', () => {
    setMatchMedia(600);
    const cmp = setup();
    const root = fixture.nativeElement as HTMLElement;
    const menu = root.querySelector('[data-testid="hamburger-btn"]') as HTMLButtonElement;
    // jsdom has a fixed 1024 px viewport, so the stylesheet's `max-width: 800px`
    // rule that shows the menu button never applies, and jsdom does not focus an
    // element that is not rendered. Show the button the way a phone does.
    menu.style.display = 'inline-flex';
    menu.focus();
    expect(document.activeElement).toBe(menu);
    menu.click();
    fixture.detectChanges();
    const drawer = root.querySelector('pl-thread-sidebar') as HTMLElement;
    const newChat = root.querySelector('[data-testid="new-chat-btn"]') as HTMLButtonElement;
    expect(cmp.sidebarOpen()).toBe(true);
    expect(document.activeElement).toBe(newChat);

    // Shift+Tab from the drawer's first control wraps inside the drawer, not
    // to the page it covers.
    const back = new KeyboardEvent('keydown', {
      key: 'Tab',
      shiftKey: true,
      bubbles: true,
      cancelable: true,
    });
    newChat.dispatchEvent(back);
    expect(back.defaultPrevented).toBe(true);
    expect(document.activeElement).not.toBe(newChat);
    expect(drawer.contains(document.activeElement)).toBe(true);

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    fixture.detectChanges();
    expect(cmp.sidebarOpen()).toBe(false);
    expect(document.activeElement).toBe(menu);
  });

  it('clicking the backdrop closes the drawer', () => {
    setMatchMedia(600);
    const cmp = setup();
    cmp.toggleSidebar();
    fixture.detectChanges();
    const backdrop = fixture.nativeElement.querySelector(
      '[data-testid="sidebar-backdrop"]',
    ) as HTMLButtonElement;
    backdrop.click();
    expect(cmp.sidebarOpen()).toBe(false);
  });

  it('hamburger button is rendered (responsive CSS hides it on desktop)', () => {
    setMatchMedia(1200);
    setup();
    const btn = fixture.nativeElement.querySelector('[data-testid="hamburger-btn"]');
    expect(btn).toBeTruthy();
  });

  // The compact header (≤ 800 px) lays the actions out with CSS only; the
  // DOM order below is what keyboard focus follows.
  it('header actions keep their order: projects, admin, language, theme, auth', () => {
    setMatchMedia(600);
    setup({ authEnabled: true });
    const actions = fixture.nativeElement.querySelector('.header-actions') as HTMLElement;
    const tags = Array.from(actions.children).map((el) => el.tagName.toLowerCase());
    expect(tags).toEqual([
      'pl-projects-entry-button',
      'pl-admin-entry-button',
      'pl-language-switch',
      'pl-theme-toggle',
      'pl-auth-status',
    ]);
  });

  it('icon-only header controls keep an accessible name and a tooltip', () => {
    setMatchMedia(600);
    setup({ authEnabled: true });
    const root = fixture.nativeElement as HTMLElement;
    const nameOf = (id: string): string => {
      const el = root.querySelector(`[data-testid="${id}"]`);
      return `${id}: ${el?.getAttribute('aria-label') ?? '-'} | ${el?.getAttribute('title') ?? '-'}`;
    };
    expect(['theme-toggle', 'auth-login'].map(nameOf)).toEqual([
      'theme-toggle: Switch to dark theme | Switch to dark theme',
      'auth-login: Sign in | Sign in',
    ]);
    expect(nameOf('hamburger-btn')).toContain('hamburger-btn: Open conversation list');
    // The language switch is a labelled select (its label is visually hidden).
    const select = root.querySelector('[data-testid="language-switch"]') as HTMLSelectElement;
    expect(select.closest('label')?.textContent).toContain('Language');
  });

  // The widths themselves were checked in a browser: jsdom has no layout. These
  // are the rules that keep the cow out of the way at 320 px.
  it('clips the cow inside the page area and keeps room for her below the questions', async () => {
    setMatchMedia(1200);
    setup();
    TestBed.inject(BrandingService).apply({
      productName: 'Polder AI',
      colors: {
        light: { accent: '#2a7354', secondary: '#7a5810' },
        dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
      },
      mascot: true,
    });
    fixture.detectChanges();
    await import('../../components/cow/cow.component');
    await vi.waitFor(() => {
      fixture.detectChanges();
      expect(fixture.nativeElement.querySelector('pl-cow')).not.toBeNull();
    });
    const root = fixture.nativeElement as HTMLElement;
    const area = getComputedStyle(root.querySelector('pl-cow')!);
    expect([area.position, area.overflow, area.pointerEvents]).toEqual([
      'absolute',
      'hidden',
      'none',
    ]);
    expect(getComputedStyle(root.querySelector('main')!).position).toBe('relative');
    expect(getComputedStyle(root.querySelector('pl-start-screen')!).marginBottom).toBe('60px');
  });

  // VoiceOver finding (#264): the product name was only reachable in the wide
  // layout. These tests check what assistive technology can reach, which does
  // not depend on the viewport: jsdom applies no media queries.
  describe('product name for assistive technology', () => {
    /** Every text and image-alt in `root` that is not under aria-hidden or a hidden element. */
    function reachableNames(root: HTMLElement): string[] {
      const names: string[] = [];
      const walk = (node: Node): void => {
        if (node instanceof HTMLElement) {
          if (node.getAttribute('aria-hidden') === 'true' || node.hidden) return;
          if (node instanceof HTMLImageElement) {
            if (node.alt) names.push(node.alt);
            return;
          }
        } else if (node.nodeType === Node.TEXT_NODE) {
          const text = node.textContent?.trim();
          if (text) names.push(text);
          return;
        }
        node.childNodes.forEach(walk);
      };
      walk(root);
      return names;
    }

    function pageNameCount(name: string): number {
      const root = fixture.nativeElement as HTMLElement;
      return reachableNames(root).filter((text) => text === name).length;
    }

    for (const width of [1200, 600]) {
      it(`${width} px: the page has one h1 with the product name, reachable once`, () => {
        setMatchMedia(width);
        setup();
        const root = fixture.nativeElement as HTMLElement;
        const headings = Array.from(root.querySelectorAll('h1,h2,h3,h4,h5,h6')).map(
          (h) => `${h.localName}:${h.textContent?.trim()}`,
        );
        expect(headings[0]).toBe('h1:Polder AI');
        expect(headings.filter((h) => h.startsWith('h1:'))).toHaveLength(1);
        expect(root.querySelector('header h1')).toBe(root.querySelector('h1'));
        // The logos (sidebar and header) are decorative, so the name is not read twice.
        expect(pageNameCount('Polder AI')).toBe(1);
      });
    }

    it('names the product once with a text mark (own name, default logo) as well', async () => {
      setMatchMedia(1200);
      setup();
      TestBed.inject(BrandingService).apply({
        productName: 'Acme Assistant',
        colors: {
          light: { accent: '#2a7354', secondary: '#7a5810' },
          dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
        },
      });
      fixture.detectChanges();
      expect(fixture.nativeElement.querySelector('h1').textContent.trim()).toBe('Acme Assistant');
      expect(pageNameCount('Acme Assistant')).toBe(1);
    });

    it('does not take the heading out of the accessibility tree on the drawer layout', () => {
      setMatchMedia(600);
      setup();
      // jsdom applies no media queries: check the rules. `display: none` on the
      // heading is what hid the name below 800 px (it is clipped there instead).
      const css = Array.from(document.head.querySelectorAll('style'))
        .map((style) => style.textContent ?? '')
        .join('\n');
      expect(css).toMatch(/\.header-title[^{]*\{[^}]*clip: ?rect/);
      expect(css).not.toMatch(/\.header-title[^{]*\{[^}]*display: ?none/);
    });
  });
});
