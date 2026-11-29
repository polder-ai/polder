/**
 * Lazy child routes for the /projects section: the list of the user's
 * projects and one project with its documents. Mounted from app.routes.ts
 * behind the projectsGuard (a UX gate; the gateway's guards are authoritative).
 *
 * Titles are translation keys (shell.titles.*), translated by
 * I18nTitleStrategy.
 */

import type { Routes } from '@angular/router';

import { ProjectDetailPageComponent } from './project-detail.component';
import { ProjectsListPageComponent } from './projects-list.component';
import { ProjectsShellComponent } from './projects-shell.component';

export const PROJECTS_ROUTES: Routes = [
  {
    path: '',
    component: ProjectsShellComponent,
    children: [
      {
        path: '',
        pathMatch: 'full',
        title: 'shell.titles.projects',
        component: ProjectsListPageComponent,
      },
      {
        path: ':id',
        title: 'shell.titles.projects',
        component: ProjectDetailPageComponent,
      },
    ],
  },
];
