/**
 * Lazy child routes for the /admin section. Mounted from app.routes.ts behind
 * the adminGuard (a UX gate; the API's RoleGuard is authoritative).
 *
 * Titles are translation keys (shell.titles.*), translated by
 * I18nTitleStrategy.
 */

import { inject } from '@angular/core';
import type { Routes } from '@angular/router';

import { AuthService } from '../../services/auth.service';

import { AccessAuditPageComponent } from './access-audit.component';
import { AccessRolesPageComponent } from './access-roles.component';
import { AdminShellComponent } from './admin-shell.component';
import { FeedbackPageComponent } from './feedback.component';
import { IndexingPageComponent } from './indexing.component';
import { SettingsPageComponent } from './settings.component';

export const ADMIN_ROUTES: Routes = [
  {
    path: '',
    component: AdminShellComponent,
    children: [
      // Single-user mode (sign-in off) has no groups to bind roles to: start on
      // the settings there.
      {
        path: '',
        pathMatch: 'full',
        redirectTo: () => (inject(AuthService).enabled() ? 'roles' : 'settings'),
      },
      {
        path: 'roles',
        title: 'shell.titles.adminRoles',
        component: AccessRolesPageComponent,
      },
      {
        path: 'audit',
        title: 'shell.titles.adminAudit',
        component: AccessAuditPageComponent,
      },
      {
        path: 'settings',
        title: 'shell.titles.adminSettings',
        component: SettingsPageComponent,
      },
      {
        path: 'indexing',
        title: 'shell.titles.adminIndexing',
        component: IndexingPageComponent,
      },
      {
        path: 'feedback',
        title: 'shell.titles.adminFeedback',
        component: FeedbackPageComponent,
      },
    ],
  },
];
