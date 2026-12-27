/**
 * Spec for the top-level routes: the admin section only matches for members
 * of the admin group (or, with sign-in off, for the single-user admin the
 * capabilities name), so nobody else downloads its chunk, the projects
 * section only while projects are available for the user, and every page has
 * a translated document title (English in tests).
 */

import { provideHttpClient } from '@angular/common/http';
import { provideHttpClientTesting } from '@angular/common/http/testing';
import { Component, provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { Title } from '@angular/platform-browser';
import { Router, RouterOutlet, TitleStrategy, provideRouter, type Routes } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import type { CapabilitiesResponse } from '@polder-ai/shared-types';
import { of } from 'rxjs';

import { routes } from './app.routes';
import { I18nTitleStrategy } from './i18n/i18n-title.strategy';
import { adminGuard } from './guards/admin.guard';
import { projectsGuard } from './guards/projects.guard';
import { ADMIN_ROUTES } from './pages/admin/admin.routes';
import { PROJECTS_ROUTES } from './pages/projects/projects.routes';
import { ApiService } from './services/api.service';
import { AuthService, type SessionUser } from './services/auth.service';
import { CapabilitiesService } from './services/capabilities.service';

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

  it('guards the projects section with canMatch, so the guard runs before its chunk loads', () => {
    const projects = routes.find((r) => r.path === 'projects');
    expect(projects?.canMatch).toEqual([projectsGuard]);
    expect(projects?.canActivate).toBeUndefined();
    expect(typeof projects?.loadChildren).toBe('function');
  });

  it('keeps the chat route lazy and exact', () => {
    const chat = routes.find((r) => r.path === '');
    expect(chat?.pathMatch).toBe('full');
    expect(typeof chat?.loadChildren).toBe('function');
  });

  it('gives every page a translation key as its title', () => {
    expect(routes.find((r) => r.path === '')?.title).toBe('shell.titles.chat');
    const projectPages = (PROJECTS_ROUTES[0]?.children ?? []).filter((r) => r.component);
    expect(projectPages.map((r) => [r.path, r.title])).toEqual([
      ['', 'shell.titles.projects'],
      [':id', 'shell.titles.projects'],
    ]);
    const pages = (ADMIN_ROUTES[0]?.children ?? []).filter((r) => r.component);
    expect(pages.map((r) => [r.path, r.title])).toEqual([
      ['roles', 'shell.titles.adminRoles'],
      ['audit', 'shell.titles.adminAudit'],
      ['settings', 'shell.titles.adminSettings'],
      ['indexing', 'shell.titles.adminIndexing'],
      ['feedback', 'shell.titles.adminFeedback'],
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

describe('navigating to /projects', () => {
  let projectsLoads: number;

  /**
   * The real routes and guard, with the projects chunk swapped for a blank
   * page (keeping the path and title) that counts how often it is loaded.
   * `loaded` is what the capabilities already say; `fresh` what the gateway
   * answers when asked.
   */
  async function visit(
    loaded: CapabilitiesResponse,
    fresh: CapabilitiesResponse,
  ): Promise<{ url: string; title: string }> {
    projectsLoads = 0;
    const testRoutes: Routes = routes.map((r) => {
      if (r.path === 'projects') {
        return {
          ...r,
          loadChildren: () => {
            projectsLoads++;
            return [{ path: '', title: 'shell.titles.projects', component: BlankPage }];
          },
        };
      }
      return r.path === '' ? { ...r, loadChildren: () => [{ path: '', component: BlankPage }] } : r;
    });
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideRouter(testRoutes),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: TitleStrategy, useClass: I18nTitleStrategy },
        { provide: CapabilitiesService, useValue: { capabilities: signal(loaded) } },
        { provide: ApiService, useValue: { getCapabilities: () => of(fresh) } },
      ],
    });
    const harness = await RouterTestingHarness.create();
    await harness.navigateByUrl('/projects');
    for (let i = 0; i < 5; i++) {
      await new Promise<void>((resolve) => setTimeout(resolve));
    }
    return { url: TestBed.inject(Router).url, title: TestBed.inject(Title).getTitle() };
  }

  const AVAILABLE: CapabilitiesResponse = {
    projects: { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf'] },
  };

  it('loads the projects routes while projects are available, and titles the page', async () => {
    expect(await visit(AVAILABLE, {})).toEqual({ url: '/projects', title: 'Projects · Polder AI' });
    expect(projectsLoads).toBe(1);
  });

  it('asks the gateway on a direct visit, before the capabilities have loaded', async () => {
    expect(await visit({}, AVAILABLE)).toEqual({ url: '/projects', title: 'Projects · Polder AI' });
    expect(projectsLoads).toBe(1);
  });

  it('sends a user without projects to the chat, without loading the projects routes', async () => {
    const off: CapabilitiesResponse = {
      projects: { available: false, maxFileSizeMb: 25, allowedExtensions: ['pdf'] },
    };
    expect(await visit(off, AVAILABLE)).toEqual({ url: '/', title: 'Polder AI' });
    expect(projectsLoads).toBe(0);
  });

  it('does the same for a gateway that predates projects', async () => {
    expect(await visit({}, {})).toEqual({ url: '/', title: 'Polder AI' });
    expect(projectsLoads).toBe(0);
  });
});
