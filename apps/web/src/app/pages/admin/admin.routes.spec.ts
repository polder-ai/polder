/**
 * Spec for the /admin child routes: Roles, Change log, Settings, Indexing and Answer
 * feedback, with translated page titles, and /admin itself landing on Roles with sign-in on
 * and on Settings in single-user mode.
 *
 * The real ADMIN_ROUTES under /admin, with the shell and pages swapped for
 * blank components so nothing loads data; the app's title strategy
 * translates the titles with the English catalog.
 */

import { Component, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { Title } from '@angular/platform-browser';
import { Router, RouterOutlet, TitleStrategy, provideRouter, type Routes } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import { provideHttpClient } from '@angular/common/http';
import { provideHttpClientTesting } from '@angular/common/http/testing';

import { I18nTitleStrategy } from '../../i18n/i18n-title.strategy';
import { AuthService } from '../../services/auth.service';
import { ADMIN_ROUTES } from './admin.routes';

@Component({ template: '' })
class BlankPage {}

@Component({ imports: [RouterOutlet], template: '<router-outlet />' })
class BlankShell {}

async function visit(url: string, signIn = true): Promise<{ url: string; title: string }> {
  const [shell] = ADMIN_ROUTES;
  const routes: Routes = [
    {
      path: 'admin',
      children: [
        {
          ...shell,
          component: BlankShell,
          children: (shell?.children ?? []).map((r) =>
            r.component ? { ...r, component: BlankPage } : r,
          ),
        },
      ],
    },
  ];
  TestBed.configureTestingModule({
    providers: [
      provideRouter(routes),
      provideHttpClient(),
      provideHttpClientTesting(),
      { provide: TitleStrategy, useClass: I18nTitleStrategy },
      { provide: AuthService, useValue: { enabled: signal(signIn).asReadonly() } },
    ],
  });
  const harness = await RouterTestingHarness.create();
  await harness.navigateByUrl(url);
  return { url: TestBed.inject(Router).url, title: TestBed.inject(Title).getTitle() };
}

describe('admin routes', () => {
  it('has exactly the Roles, Change log, Settings, Indexing and Answer feedback pages', () => {
    const [shell] = ADMIN_ROUTES;
    const paths = (shell?.children ?? []).filter((r) => r.component).map((r) => r.path);
    expect(paths).toEqual(['roles', 'audit', 'settings', 'indexing', 'feedback']);
  });

  it('lands /admin on Roles with sign-in on', async () => {
    expect((await visit('/admin')).url).toBe('/admin/roles');
  });

  it('lands /admin on Settings in single-user mode (no groups to bind roles to)', async () => {
    expect((await visit('/admin', false)).url).toBe('/admin/settings');
  });

  for (const [path, title] of [
    ['roles', 'Roles · Administration · Polder AI'],
    ['audit', 'Change log · Administration · Polder AI'],
    ['settings', 'Settings · Administration · Polder AI'],
    ['indexing', 'Indexing · Administration · Polder AI'],
    ['feedback', 'Answer feedback · Administration · Polder AI'],
  ] as const) {
    it(`/admin/${path} has a translated title`, async () => {
      expect(await visit(`/admin/${path}`)).toEqual({ url: `/admin/${path}`, title });
    });
  }
});
