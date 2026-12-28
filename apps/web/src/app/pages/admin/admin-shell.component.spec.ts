/**
 * The admin section's shell: its navigation, and it watches the gateway.
 *
 * The shell is "Administration" with one group in its sub-navigation:
 * Access (Roles, Change log); up to 800 px it becomes tabs that wrap. Texts
 * are asserted in English, the catalog tests run with.
 *
 * An admin page can be the first page opened (a bookmark, a reload), with no
 * chat page to start the connectivity poll. The shell starts it and shows the
 * offline banner above its top bar, as the chat page does; the comeback the
 * poll then sees is what makes the pages load again what failed.
 *
 * The real ConnectivityService runs against a stubbed global fetch (the
 * /healthz answer), so nothing reaches the network; its 10 s timer is paused
 * right after the shell has started it. Portable on purpose: plain stubs, no
 * runner-specific spies or clocks.
 */

import { provideZonelessChangeDetection, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { Router, provideRouter } from '@angular/router';

import { environment } from '../../../environments/environment';
import { AuthService, type SessionUser } from '../../services/auth.service';
import { HIDDEN_VIEW, type LoginView } from '../../services/login-flow';
import { ConnectivityService } from '../../services/connectivity.service';
import { GATEWAY_RECONNECTS } from '../../services/gateway-reconnect.util';
import { AdminShellComponent } from './admin-shell.component';

const HEALTHZ_URL = `${environment.apiBaseUrl}/healthz`;
const THEME_STORAGE_KEY = 'polder.theme';
const ADMIN: SessionUser = { sub: 'u-1', username: 'alex', authorized: true, admin: true };

/** Lets the probe's fetch settle, then re-renders. */
async function settle(fixture: ComponentFixture<unknown>): Promise<void> {
  for (let i = 0; i < 3; i++) {
    await new Promise<void>((resolve) => setTimeout(resolve));
    fixture.detectChanges();
  }
}

describe('AdminShellComponent', () => {
  const realFetch = globalThis.fetch;
  let gatewayUp: boolean;
  let requested: string[];
  /** Whether sign-in is on (OIDC); off is single-user mode. */
  const signInState = signal(true);
  beforeEach(() => {
    gatewayUp = true;
    requested = [];
    signInState.set(true);
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      requested.push(typeof input === 'string' || input instanceof URL ? String(input) : input.url);
      if (!gatewayUp) {
        throw new TypeError('Failed to fetch');
      }
      return new Response('{"status":"ok"}', { status: 200 });
    }) as typeof fetch;
    const auth: Partial<AuthService> = {
      user: signal(ADMIN).asReadonly(),
      loading: signal(false).asReadonly(),
      enabled: signInState.asReadonly(),
      loginView: signal<LoginView>(HIDDEN_VIEW).asReadonly(),
      login: () => undefined,
      logout: () => Promise.resolve(),
    };
    TestBed.configureTestingModule({
      imports: [AdminShellComponent],
      providers: [
        provideZonelessChangeDetection(),
        provideRouter([]),
        { provide: AuthService, useValue: auth },
      ],
    });
  });

  afterEach(() => {
    globalThis.fetch = realFetch;
    // The shell's theme toggle applies the theme on <html>.
    localStorage.removeItem(THEME_STORAGE_KEY);
    document.documentElement.removeAttribute('data-theme');
  });

  /** Opens the admin section as the first page, as after a reload. */
  async function open() {
    const fixture = TestBed.createComponent(AdminShellComponent);
    // Noted before this spec injects the service itself (to pause its
    // timer): what the shell asked for on its own.
    const askedAtOpen = [...requested];
    const connectivity = TestBed.inject(ConnectivityService);
    connectivity.pause();
    fixture.detectChanges();
    await settle(fixture);
    const el = fixture.nativeElement as HTMLElement;
    const banner = (): HTMLElement | null =>
      el.querySelector('[data-testid="error-banner-offline"]');
    return { fixture, el, connectivity, banner, askedAtOpen };
  }

  it('is titled Administration and groups its navigation under Access and Platform', async () => {
    const { el } = await open();
    expect(el.querySelector('.admin-title')?.textContent?.trim()).toBe('Administration');
    const nav = el.querySelector('nav.admin-nav')!;
    expect(nav.getAttribute('aria-label')).toBe('Administration sections');
    const groups = Array.from(nav.querySelectorAll<HTMLElement>(':scope > .nav-group'));
    expect(
      groups.map((g) => {
        const heading = el.querySelector(`#${g.getAttribute('aria-labelledby')}`);
        return {
          role: g.getAttribute('role'),
          heading: heading?.textContent?.trim(),
          links: Array.from(g.querySelectorAll<HTMLAnchorElement>('a.nav-item')).map((a) => [
            a.textContent?.trim(),
            a.getAttribute('href'),
          ]),
        };
      }),
    ).toEqual([
      {
        role: 'group',
        heading: 'Access',
        links: [
          ['Roles', '/roles'],
          ['Change log', '/audit'],
        ],
      },
      {
        role: 'group',
        heading: 'Platform',
        links: [
          ['Settings', '/settings'],
          ['Indexing', '/indexing'],
          ['Answer feedback', '/feedback'],
        ],
      },
    ]);
  });

  it('links to the documents folder (the setup wizard) only in single-user mode', async () => {
    const signedIn = await open();
    expect(signedIn.el.querySelector('[data-testid="admin-folder"]')).toBeNull();
    signedIn.fixture.destroy();

    signInState.set(false);
    const { el } = await open();
    const platform = el.querySelector('[aria-labelledby="admin-nav-platform"]')!;
    expect(
      Array.from(platform.querySelectorAll<HTMLAnchorElement>('a.nav-item')).map((a) => [
        a.textContent?.trim(),
        a.getAttribute('href'),
      ]),
    ).toEqual([
      ['Settings', '/settings'],
      ['Indexing', '/indexing'],
      ['Answer feedback', '/feedback'],
      ['Documents folder', '/setup'],
    ]);
  });

  it('has a back link to the chat and the language switch next to the theme toggle', async () => {
    const { el } = await open();
    const back = el.querySelector('[data-testid="admin-back"]')!;
    expect(back.getAttribute('href')).toBe('/');
    expect(back.getAttribute('aria-label')).toBe('Back to chat');
    const actions = Array.from(el.querySelector('.admin-actions')!.children).map(
      (c) => c.localName,
    );
    expect(actions).toEqual(['pl-language-switch', 'pl-theme-toggle', 'pl-auth-status']);
  });

  it('says which page is open, not by color alone', async () => {
    TestBed.inject(Router).resetConfig([{ path: 'audit', children: [] }]);
    const { fixture, el } = await open();
    await TestBed.inject(Router).navigateByUrl('/audit');
    await settle(fixture);
    const current = [...el.querySelectorAll('a.nav-item[aria-current]')];
    expect(current.map((a) => [a.textContent?.trim(), a.getAttribute('aria-current')])).toEqual([
      ['Change log', 'page'],
    ]);
  });

  it('turns the groups into tabs that wrap up to 800 px', async () => {
    await open();
    // jsdom applies no media queries: check the phone rules exist. On a wide
    // screen both lists run in a column, so a row can only be the phone rule.
    const css = Array.from(document.head.querySelectorAll('style'))
      .map((style) => style.textContent ?? '')
      .join('\n');
    expect(css).toMatch(/@media \(max-width: ?800px\)/);
    expect(css).toMatch(/\.admin-nav[^{]*\{[^}]*flex-direction: ?row/);
    expect(css).toMatch(/\.nav-group[^{]*\{[^}]*flex-direction: ?row/);
    // No tab is out of view: both lists wrap, and neither scrolls.
    expect(css).toMatch(/\.admin-nav[^{]*\{[^}]*flex-wrap: ?wrap/);
    expect(css).toMatch(/\.nav-group[^{]*\{[^}]*flex-wrap: ?wrap/);
    expect(css).not.toMatch(/\.admin-nav[^{]*\{[^}]*overflow-x/);
  });

  it('starts the connectivity poll: its first probe asks the gateway at once', async () => {
    const { connectivity, banner, askedAtOpen } = await open();
    expect(askedAtOpen).toEqual([HEALTHZ_URL]);
    expect(connectivity.probed()).toBe(true);
    expect(banner()).toBeNull();
  });

  it('shows the offline banner above the top bar while the gateway is down', async () => {
    gatewayUp = false;
    const { el, banner } = await open();
    expect(banner()?.textContent ?? '').toContain('No connection to the server');
    // Placed as on the chat page: first in the shell's one-screen column.
    const column = el.querySelector('.admin');
    expect(Array.from(column?.children ?? []).map((child) => child.localName)).toEqual([
      'pl-error-banner',
      'header',
      'div',
    ]);
  });

  it('clears the banner once the gateway is back, and counts the comeback the pages reload on', async () => {
    gatewayUp = false;
    const { fixture, connectivity, banner } = await open();
    expect(banner()).not.toBeNull();

    gatewayUp = true;
    await connectivity.probeOnce();
    await settle(fixture);

    expect(banner()).toBeNull();
    expect(TestBed.inject(GATEWAY_RECONNECTS)()).toBe(1);
    expect(requested).toEqual([HEALTHZ_URL, HEALTHZ_URL]);
  });
});
