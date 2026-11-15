/**
 * Spec for the top-level routes: the admin section only matches for members
 * of the admin group (or, with sign-in off, for the single-user admin the
 * capabilities name), so nobody else downloads its chunk, and every page has
 * a translated document title (English in tests).
 */

import { provideHttpClient } from '@angular/common/http';
import { provideHttpClientTesting } from '@angular/common/http/testing';
import { Component, provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { Title } from '@angular/platform-browser';
import { Router, RouterOutlet, TitleStrategy, provideRouter, type Routes } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import { of } from 'rxjs';

import { routes } from './app.routes';
import { I18nTitleStrategy } from './i18n/i18n-title.strategy';
import { adminGuard } from './guards/admin.guard';
import { ADMIN_ROUTES } from './pages/admin/admin.routes';
import { ApiService } from './services/api.service';
import { AuthService, type SessionUser } from './services/auth.service';

@Component({ template: '' })
class BlankPage {}

@Component({ imports: [RouterOutlet], template: '<router-outlet />' })
class BlankShell {}

const ADMIN: SessionUser = { sub: 'u-1', username: 'alex', authorized: true, admin: true };

describe('app routes', () => {
  it('guards the admin section with canMatch, so the guard runs before its chunk loads', () => {
    const admin = routes.find((r) => r.path === 'admin');
    expect(admin?.canMatch).toEqual([adminGuard]);
    expect(admin?.canActivate).toBeUndefined();
    expect(typeof admin?.loadChildren).toBe('function');
  });

  it('keeps the chat route lazy and exact', () => {
    const chat = routes.find((r) => r.path === '');
    expect(chat?.pathMatch).toBe('full');
    expect(typeof chat?.loadChildren).toBe('function');
  });

  it('gives every page a translation key as its title', () => {
    expect(routes.find((r) => r.path === '')?.title).toBe('shell.titles.chat');
    const pages = (ADMIN_ROUTES[0]?.children ?? []).filter((r) => r.component);
    expect(pages.map((r) => [r.path, r.title])).toEqual([
      ['roles', 'shell.titles.adminRoles'],
      ['audit', 'shell.titles.adminAudit'],
      ['settings', 'shell.titles.adminSettings'],
    ]);
  });

  describe('navigating to /admin', () => {
    let adminLoads: number;

    /**
     * The real routes and guard. The lazy chunks are swapped for blank pages
     * (keeping the admin section's paths, titles and redirect) that count how
     * often the admin routes are loaded.
     */
    async function visit(
      user: SessionUser | null,
      url: string,
      singleUser: { admin: boolean } | null = null,
    ): Promise<{ url: string; title: string }> {
      adminLoads = 0;
      const [shell] = ADMIN_ROUTES;
      const blankAdmin: Routes = [
        {
          ...shell,
          component: BlankShell,
          children: (shell?.children ?? []).map((r) =>
            r.component ? { ...r, component: BlankPage } : r,
          ),
        },
      ];
      const testRoutes: Routes = routes.map((r) => {
        if (r.path === 'admin') {
          return {
            ...r,
            loadChildren: () => {
              adminLoads++;
              return blankAdmin;
            },
          };
        }
        return r.path === ''
          ? { ...r, loadChildren: () => [{ path: '', component: BlankPage }] }
          : r;
      });
      const auth: Pick<AuthService, 'refresh' | 'enabled' | 'reachable'> = {
        refresh: async () => user,
        enabled: signal(singleUser === null).asReadonly(),
        reachable: signal(true).asReadonly(),
      };
      const api: Pick<ApiService, 'getCapabilities'> = {
        getCapabilities: () => of(singleUser?.admin ? { admin: true } : {}),
      };
      TestBed.configureTestingModule({
        providers: [
          provideZonelessChangeDetection(),
          provideRouter(testRoutes),
          provideHttpClient(),
          provideHttpClientTesting(),
          { provide: TitleStrategy, useClass: I18nTitleStrategy },
          { provide: AuthService, useValue: auth },
          { provide: ApiService, useValue: api },
        ],
      });
      const harness = await RouterTestingHarness.create();
      await harness.navigateByUrl(url);
      // A redirect from the guard starts a second navigation; let it finish.
      for (let i = 0; i < 5; i++) {
        await new Promise<void>((resolve) => setTimeout(resolve));
      }
      return { url: TestBed.inject(Router).url, title: TestBed.inject(Title).getTitle() };
    }

    it('sends a signed-in user without admin access to the chat, without loading the admin routes', async () => {
      expect(await visit({ ...ADMIN, admin: false }, '/admin/roles')).toEqual({
        url: '/',
        title: 'Polder AI',
      });
      expect(adminLoads).toBe(0);
    });

    it('does the same for a signed-out visitor', async () => {
      expect(await visit(null, '/admin/audit')).toEqual({ url: '/', title: 'Polder AI' });
      expect(adminLoads).toBe(0);
    });

    it('loads the admin routes for an admin and titles the page', async () => {
      expect(await visit(ADMIN, '/admin')).toEqual({
        url: '/admin/roles',
        title: 'Roles · Administration · Polder AI',
      });
      expect(adminLoads).toBe(1);
    });

    it('single-user mode: lets the claimed admin in, on the settings', async () => {
      expect(await visit(null, '/admin', { admin: true })).toEqual({
        url: '/admin/settings',
        title: 'Settings · Administration · Polder AI',
      });
      expect(adminLoads).toBe(1);
    });

    it('single-user mode: sends everybody else to the chat', async () => {
      expect(await visit(null, '/admin/settings', { admin: false })).toEqual({
        url: '/',
        title: 'Polder AI',
      });
      expect(adminLoads).toBe(0);
    });
  });
});
