/**
 * Top-level routes for the Polder web app: the chat at `/`, the user's
 * projects under `/projects`, the administration under `/admin`, and the
 * setup wizard at `/setup`. Titles are translation keys (I18nTitleStrategy).
 */

import type { Routes } from '@angular/router';

import { adminGuard } from './guards/admin.guard';
import { projectsGuard } from './guards/projects.guard';

export const routes: Routes = [
  {
    // Lazy children keep marked and highlight.js (the chat page's Markdown
    // rendering) out of the initial bundle. `full` keeps /admin from
    // loading the chat chunk just to try matching its children.
    path: '',
    pathMatch: 'full',
    title: 'shell.titles.chat',
    loadChildren: () => import('./pages/chat/chat.routes').then((m) => m.CHAT_ROUTES),
  },
  {
    // The user's own document collections. Gated on the capabilities (a UX
    // gate; the gateway's guards are authoritative); canMatch keeps the chunk
    // from everybody who cannot use projects.
    path: 'projects',
    canMatch: [projectsGuard],
    loadChildren: () => import('./pages/projects/projects.routes').then((m) => m.PROJECTS_ROUTES),
  },
  {
    // Gated on the configured admin group (a UX gate; the API's RoleGuard
    // is authoritative).
    // canMatch runs before the lazy children load, so a non-admin never
    // downloads the admin chunk.
    path: 'admin',
    canMatch: [adminGuard],
    loadChildren: () => import('./pages/admin/admin.routes').then((m) => m.ADMIN_ROUTES),
  },
  {
    // The setup wizard (#48): standalone, outside the admin shell, for the same administrator
    // (a UX gate; the gateway's setup routes check again). canMatch keeps its chunk from
    // everybody else.
    path: 'setup',
    canMatch: [adminGuard],
    title: 'setup.pageTitle',
    loadComponent: () => import('./pages/setup/setup.component').then((m) => m.SetupPageComponent),
  },
  {
    path: '**',
    redirectTo: '',
  },
];
