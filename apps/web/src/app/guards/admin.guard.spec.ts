/**
 * Spec for `adminGuard`: only members of the admin group get into /admin (with
 * sign-in off: the single-user admin the capabilities name); everybody else
 * is sent back to the chat.
 *
 * The router runs the guard on every /admin/* navigation, and the gateway
 * throttles /api/auth/me per user, so the guard reuses a session answer
 * from the last minute (and joins the start-up probe) instead of asking on
 * every tab switch. The second block runs the real guard and AuthService in
 * a router, with /api/auth/me on HttpTestingController.
 *
 * Portable on purpose (plain describe/it/expect, hand-written stubs, no fake
 * clocks): a probe "over a minute old" is made by shifting Date.now for the
 * duration of one navigation.
 */

import { provideHttpClient, withXhr } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { Component, provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { Router, UrlTree, provideRouter, type Routes } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import type { CapabilitiesResponse } from '@polder-ai/shared-types';
import { type Observable, of, throwError } from 'rxjs';

import { environment } from '../../environments/environment';
import { ApiService } from '../services/api.service';
import { AuthService, type RefreshOptions, type SessionUser } from '../services/auth.service';
import { ConnectivityService } from '../services/connectivity.service';
import { ADMIN_GUARD_REUSE_MS, adminGuard } from './admin.guard';

const ADMIN: SessionUser = { sub: 'u-1', username: 'j.jansen', authorized: true, admin: true };
const ME_URL = `${environment.apiBaseUrl}/api/auth/me`;

/** Lets pending promises, the router's included, run on. */
async function settle(rounds = 3): Promise<void> {
  for (let i = 0; i < rounds; i++) {
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  }
}

describe('adminGuard', () => {
  let probes: number;
  let asked: RefreshOptions | undefined;

  let capabilityCalls: number;

  /**
   * `signIn`: what /me said (on, off = 404, or no usable answer); `caps`: what
   * GET /api/config/capabilities answers in single-user mode.
   */
  function setup(
    user: SessionUser | null,
    signIn: 'on' | 'off' | 'unknown' = 'on',
    caps: Observable<CapabilitiesResponse> = of({}),
  ): void {
    probes = 0;
    asked = undefined;
    capabilityCalls = 0;
    const auth: Pick<AuthService, 'refresh' | 'enabled' | 'reachable'> = {
      refresh: async (options?: RefreshOptions) => {
        probes++;
        asked = options;
        return user;
      },
      enabled: signal(signIn === 'on').asReadonly(),
      reachable: signal(signIn !== 'unknown').asReadonly(),
    };
    const api: Pick<ApiService, 'getCapabilities'> = {
      getCapabilities: () => {
        capabilityCalls++;
        return caps;
      },
    };
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideRouter([]),
        { provide: AuthService, useValue: auth },
        { provide: ApiService, useValue: api },
      ],
    });
  }

  /** Runs the guard the way the router does; its arguments are unused. */
  async function run(): Promise<unknown> {
    return await TestBed.runInInjectionContext(() => adminGuard({} as never, [], {} as never));
  }

  function redirect(result: unknown): string | null {
    return result instanceof UrlTree ? TestBed.inject(Router).serializeUrl(result) : null;
  }

  it('lets an admin-group member through', async () => {
    setup(ADMIN);
    expect(await run()).toBe(true);
    expect(probes).toBe(1);
  });

  it('sends a signed-in user outside the admin group back to the chat', async () => {
    setup({ ...ADMIN, admin: false });
    expect(redirect(await run())).toBe('/');
  });

  it('sends a signed-out visitor back to the chat', async () => {
    setup(null);
    expect(redirect(await run())).toBe('/');
  });

  describe('single-user mode (sign-in off)', () => {
    it('lets in the browser the capabilities call an admin', async () => {
      setup(null, 'off', of({ admin: true }));
      expect(await run()).toBe(true);
      expect(capabilityCalls).toBe(1);
    });

    it('sends everybody else back to the chat', async () => {
      setup(null, 'off', of({}));
      expect(redirect(await run())).toBe('/');
    });

    it('sends the visitor to the chat when the capabilities fail', async () => {
      setup(
        null,
        'off',
        throwError(() => new Error('down')),
      );
      expect(redirect(await run())).toBe('/');
    });

    it('does not ask the capabilities without a usable /me answer, nor with sign-in on', async () => {
      setup(null, 'unknown', of({ admin: true }));
      expect(redirect(await run())).toBe('/');
      TestBed.resetTestingModule();
      setup({ ...ADMIN, admin: false }, 'on', of({ admin: true }));
      expect(redirect(await run())).toBe('/');
      expect(capabilityCalls).toBe(0);
    });
  });

  it('asks for a session answer at most a minute old', async () => {
    setup(ADMIN);
    await run();
    expect(asked).toEqual({ maxAgeMs: 60_000 });
    expect(ADMIN_GUARD_REUSE_MS).toBe(60_000);
  });

  describe('with the real AuthService in a router', () => {
    @Component({ template: '' })
    class BlankPage {}

    const ROUTES: Routes = [
      { path: '', component: BlankPage },
      {
        path: 'admin',
        canMatch: [adminGuard],
        children: [
          { path: 'channels', component: BlankPage },
          { path: 'digests', component: BlankPage },
          { path: 'history', component: BlankPage },
        ],
      },
    ];

    let http: HttpTestingController;
    let harness: RouterTestingHarness;
    const realNow = Date.now;

    beforeEach(async () => {
      TestBed.configureTestingModule({
        providers: [
          provideRouter(ROUTES),
          provideHttpClient(withXhr()),
          provideHttpClientTesting(),
          // AuthService only asks for the poller once /me gets no answer.
          {
            provide: ConnectivityService,
            useValue: { online: signal(true).asReadonly(), probed: signal(false).asReadonly() },
          },
        ],
      });
      http = TestBed.inject(HttpTestingController);
      harness = await RouterTestingHarness.create();
    });

    afterEach(() => {
      Date.now = realNow;
      http.verify();
    });

    function url(): string {
      return TestBed.inject(Router).url;
    }

    /** Deep link to /admin/digests at start-up; the start-up probe answers `answer`. */
    async function openAdmin(
      answer: (req: ReturnType<HttpTestingController['expectOne']>) => void,
    ): Promise<void> {
      const landing = harness.navigateByUrl('/admin/digests');
      await settle();
      answer(http.expectOne(ME_URL));
      await landing;
      await settle();
    }

    it('joins the start-up probe and sends no /me for admin tab switches', async () => {
      await openAdmin((req) => req.flush(ADMIN));
      expect(url()).toBe('/admin/digests');

      for (const tab of [
        '/admin/channels',
        '/admin/history',
        '/admin/digests',
        '/admin/channels',
      ]) {
        await harness.navigateByUrl(tab);
        expect(url()).toBe(tab);
      }

      http.expectNone(ME_URL);
    });

    it('asks again once the last answer is over a minute old', async () => {
      await openAdmin((req) => req.flush(ADMIN));

      Date.now = () => realNow() + ADMIN_GUARD_REUSE_MS + 1_000;
      const tab = harness.navigateByUrl('/admin/history');
      await settle();
      http.expectOne(ME_URL).flush(ADMIN);
      await tab;

      expect(url()).toBe('/admin/history');
    });

    it('keeps a signed-in admin in when that new probe is throttled', async () => {
      await openAdmin((req) => req.flush(ADMIN));

      Date.now = () => realNow() + ADMIN_GUARD_REUSE_MS + 1_000;
      const tab = harness.navigateByUrl('/admin/channels');
      await settle();
      http
        .expectOne(ME_URL)
        .flush({ statusCode: 429 }, { status: 429, statusText: 'Too Many Requests' });
      await tab;
      await settle();

      expect(url()).toBe('/admin/channels');
      expect(TestBed.inject(AuthService).user()).toEqual(ADMIN);
    });

    it('sends a visitor without a known session to the chat when the gateway gives no answer', async () => {
      await openAdmin((req) => req.error(new ProgressEvent('network')));

      expect(url()).toBe('/');
    });

    it('sends a signed-in user outside the admin group to the chat, reusing the answer', async () => {
      await openAdmin((req) => req.flush({ ...ADMIN, admin: false }));
      expect(url()).toBe('/');

      await harness.navigateByUrl('/admin/history');
      await settle();

      expect(url()).toBe('/');
      http.expectNone(ME_URL);
    });
  });
});
