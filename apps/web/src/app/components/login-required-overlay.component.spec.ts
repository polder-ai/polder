/**
 * `LoginRequiredOverlayComponent` with the real `AuthService`.
 *
 * On the first 401 of a page load the app signs the user in by itself: the
 * overlay then shows only a calm "Signing you in…" status
 * (no card, no button) while the browser leaves for the login. The card with
 * a button appears for the safety nets — loop guard, just logged out, a
 * callback error, autoLogin off, a session that ended later — each with its
 * own fixed text (asserted in English, the catalog tests run with; the
 * reasons from an API code use errors.auth.*). It stays away while the gateway cannot be reached (the
 * offline banner covers that) and when Keycloak is off (404) or a session
 * exists.
 *
 * /api/auth/me goes through HttpTestingController; ConnectivityService is a
 * stub whose signals stand in for the /healthz poll; the page (navigation,
 * URL) is a stand-in AUTH_BROWSER over jsdom's sessionStorage.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';

import { environment } from '../../environments/environment';
import { AuthService } from '../services/auth.service';
import { ConnectivityService } from '../services/connectivity.service';
import {
  AUTH_BROWSER,
  AUTO_LOGIN_AT_KEY,
  type AuthBrowser,
  LOGGED_OUT_KEY,
} from '../services/login-flow';
import { LoginRequiredOverlayComponent } from './login-required-overlay.component';

const ME_URL = `${environment.apiBaseUrl}/api/auth/me`;
const LOGIN_URL = `${environment.apiBaseUrl}/api/auth/login`;
const UNAUTHORIZED = { status: 401, statusText: 'Unauthorized' };
/** The gateway's 401 body with autoLogin switched off in polder.yaml. */
const MANUAL_ONLY = {
  statusCode: 401,
  message: 'No session cookie',
  error: 'Unauthorized',
  autoLogin: false,
};

describe('LoginRequiredOverlayComponent', () => {
  let fixture: ComponentFixture<LoginRequiredOverlayComponent>;
  let http: HttpTestingController;
  const online = signal(true);
  const probed = signal(false);
  let navigations: string[];
  let pageUrl: string;
  const page: AuthBrowser = {
    navigate: (url) => navigations.push(url),
    storage: () => sessionStorage,
    currentUrl: () => pageUrl,
    replaceUrl: () => undefined,
  };

  beforeEach(() => {
    online.set(true);
    probed.set(false);
    navigations = [];
    pageUrl = 'https://127.0.0.1:4200/';
    sessionStorage.clear();
    TestBed.configureTestingModule({
      imports: [LoginRequiredOverlayComponent],
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: AUTH_BROWSER, useValue: page },
        {
          provide: ConnectivityService,
          useValue: { online: online.asReadonly(), probed: probed.asReadonly() },
        },
      ],
    });
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => {
    http.verify();
    sessionStorage.clear();
  });

  /** Opens the page: AuthService starts and sends its first probe. */
  function open(): void {
    fixture = TestBed.createComponent(LoginRequiredOverlayComponent);
    fixture.detectChanges();
  }

  /** Lets the probe settle, then renders. */
  async function render(): Promise<void> {
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
    fixture.detectChanges();
    await fixture.whenStable();
  }

  function root(): HTMLElement {
    return fixture.nativeElement as HTMLElement;
  }

  function overlay(): HTMLElement | null {
    return root().querySelector('[data-testid="login-required-overlay"]');
  }

  function redirecting(): HTMLElement | null {
    return root().querySelector('[data-testid="login-redirecting"]');
  }

  function button(): HTMLButtonElement {
    return overlay()!.querySelector('[data-testid="login-required-button"]') as HTMLButtonElement;
  }

  it('shows nothing while the first probe is in flight', () => {
    open();
    expect(overlay()).toBeNull();
    expect(redirecting()).toBeNull();
    http.expectOne(ME_URL).flush(null, UNAUTHORIZED);
  });

  it('signs in automatically after the first 401, showing only a calm status', async () => {
    open();
    http.expectOne(ME_URL).flush(null, UNAUTHORIZED);
    await render();

    expect(navigations).toEqual([LOGIN_URL]);
    expect(overlay()).toBeNull();
    expect(redirecting()).not.toBeNull();
    expect(redirecting()!.querySelector('button')).toBeNull();
    // Announced through the polite live region that was already in the DOM.
    const status = root().querySelector('[data-testid="login-status"]')!;
    expect(status.getAttribute('role')).toBe('status');
    expect(status.getAttribute('aria-live')).toBe('polite');
    expect(status.textContent).toContain('Signing you in…');
  });

  it('keeps Tab from reaching the page behind while redirecting', async () => {
    open();
    http.expectOne(ME_URL).flush(null, UNAUTHORIZED);
    await render();

    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    document.body.dispatchEvent(tab);
    expect(tab.defaultPrevented).toBe(true);
  });

  it('keeps Tab and Shift+Tab on its login button, away from the chat behind it', async () => {
    open();
    http.expectOne(ME_URL).flush(MANUAL_ONLY, UNAUTHORIZED);
    await render();
    const login = button();
    const behind = document.createElement('button');
    document.body.appendChild(behind);
    try {
      behind.focus();
      const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
      behind.dispatchEvent(tab);
      expect(tab.defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(login);

      const back = new KeyboardEvent('keydown', {
        key: 'Tab',
        shiftKey: true,
        bubbles: true,
        cancelable: true,
      });
      login.dispatchEvent(back);
      expect(back.defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(login);
    } finally {
      behind.remove();
    }
  });

  it('leaves Tab alone while it is not shown', async () => {
    open();
    http.expectOne(ME_URL).flush(null, { status: 404, statusText: 'Not Found' });
    await render();
    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    document.body.dispatchEvent(tab);
    expect(tab.defaultPrevented).toBe(false);
  });

  it('shows nothing while the gateway cannot be reached, and signs in once it answers 401', async () => {
    open();
    http.expectOne(ME_URL).error(new ProgressEvent('network'));
    await render();
    expect(overlay()).toBeNull();
    expect(redirecting()).toBeNull();

    // The health poll finds the gateway down, then up again.
    probed.set(true);
    online.set(false);
    await render();
    http.expectNone(ME_URL);
    expect(overlay()).toBeNull();

    online.set(true);
    await render();
    http.expectOne(ME_URL).flush(null, UNAUTHORIZED);
    await render();

    expect(redirecting()).not.toBeNull();
    expect(navigations).toEqual([LOGIN_URL]);
  });

  it('shows nothing when Keycloak is off (404)', async () => {
    open();
    http.expectOne(ME_URL).flush(null, { status: 404, statusText: 'Not Found' });
    await render();

    expect(overlay()).toBeNull();
    expect(redirecting()).toBeNull();
    expect(navigations).toEqual([]);
  });

  it('shows nothing for a signed-in user', async () => {
    open();
    http.expectOne(ME_URL).flush({ sub: 'u-1', authorized: true, admin: false });
    await render();

    expect(overlay()).toBeNull();
    expect(redirecting()).toBeNull();
  });

  describe('manual login, with a fixed text per reason', () => {
    interface Case {
      name: string;
      /** Prepares the tab before the page opens. */
      before?: () => void;
      /** The first /me answer. */
      answer?: [body: object | null, status: { status: number; statusText: string }];
      title: string;
      action: string;
    }

    const cases: Case[] = [
      {
        name: 'autoLogin switched off',
        answer: [MANUAL_ONLY, UNAUTHORIZED],
        title: 'Sign-in required',
        action: 'Sign in',
      },
      {
        name: 'loop guard (automatic attempt < 30 s ago)',
        before: () => sessionStorage.setItem(AUTO_LOGIN_AT_KEY, String(Date.now() - 3_000)),
        title: 'Automatic sign-in did not work',
        action: 'Sign in again',
      },
      {
        name: 'just logged out',
        before: () => sessionStorage.setItem(LOGGED_OUT_KEY, '1'),
        title: 'You are signed out',
        action: 'Sign in again',
      },
      {
        name: 'no access (auth_error=forbidden)',
        before: () => (pageUrl = 'https://127.0.0.1:4200/?auth_error=forbidden'),
        title: 'You have no access to Polder AI',
        action: 'Try again',
      },
      {
        name: 'no access (403 group_required)',
        answer: [
          { statusCode: 403, error: 'Forbidden', message: 'x', code: 'group_required' },
          { status: 403, statusText: 'Forbidden' },
        ],
        title: 'You have no access to Polder AI',
        action: 'Try again',
      },
      {
        name: 'login failed (auth_error=failed)',
        before: () => (pageUrl = 'https://127.0.0.1:4200/?auth_error=failed'),
        title: 'Sign-in failed',
        action: 'Sign in again',
      },
      {
        name: 'login cancelled (auth_error=cancelled)',
        before: () => (pageUrl = 'https://127.0.0.1:4200/?auth_error=cancelled'),
        title: 'Sign-in cancelled',
        action: 'Sign in',
      },
      {
        name: 'unknown auth_error, never rendered',
        before: () => (pageUrl = 'https://127.0.0.1:4200/?auth_error=%3Cb%3Epwned%3C%2Fb%3E'),
        title: 'Sign-in failed',
        action: 'Sign in again',
      },
    ];

    for (const c of cases) {
      it(`${c.name}: "${c.title}" with "${c.action}"`, async () => {
        c.before?.();
        open();
        const [body, status] = c.answer ?? [null, UNAUTHORIZED];
        http.expectOne(ME_URL).flush(body, status);
        await render();

        expect(navigations).toEqual([]);
        expect(redirecting()).toBeNull();
        const card = overlay()!;
        expect(card.getAttribute('role')).toBe('dialog');
        expect(card.querySelector('h2')!.textContent!.trim()).toBe(c.title);
        expect(button().textContent!.trim()).toBe(c.action);
        expect(card.textContent).not.toContain('grp-polder-admins');
        expect(card.textContent).not.toContain('{{');
        expect(card.textContent).not.toContain('pwned');

        button().click();
        expect(navigations).toEqual([LOGIN_URL]);
        expect(sessionStorage.getItem(LOGGED_OUT_KEY)).toBeNull();
      });
    }

    it('session expired later in the page load: "Your session has expired", no redirect', async () => {
      open();
      http.expectOne(ME_URL).flush({ sub: 'u-1', authorized: true, admin: false });
      await render();
      expect(overlay()).toBeNull();

      const later = TestBed.inject(AuthService).refresh();
      http.expectOne(ME_URL).flush(null, UNAUTHORIZED);
      await later;
      await render();

      expect(navigations).toEqual([]);
      expect(overlay()!.querySelector('h2')!.textContent!.trim()).toBe('Your session has expired');
      expect(button().textContent!.trim()).toBe('Sign in again');
    });

    it('access settings changed later in the page load (session_outdated)', async () => {
      open();
      http.expectOne(ME_URL).flush({ sub: 'u-1', authorized: true, admin: false });
      await render();

      const later = TestBed.inject(AuthService).refresh();
      http
        .expectOne(ME_URL)
        .flush(
          { statusCode: 401, message: 'x', code: 'session_outdated', autoLogin: true },
          UNAUTHORIZED,
        );
      await later;
      await render();

      expect(navigations).toEqual([]);
      expect(overlay()!.querySelector('h2')!.textContent!.trim()).toBe('Your access has changed');
    });
  });
});
