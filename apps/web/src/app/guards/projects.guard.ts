/**
 * projectsGuard — FE UX gate for the /projects section.
 *
 * Lets the routes match only while the gateway says projects are available
 * for this user (`capabilities.projects.available`); everybody else goes to
 * the chat. Used as canMatch, so the projects chunk is never downloaded for
 * them. The capabilities the app already loaded decide when they carry a
 * `projects` entry; otherwise (a page opened directly, before they settled)
 * the guard asks the gateway once. A failed call sends the visitor to the
 * chat. A convenience gate only: the gateway's guards are authoritative.
 */

import { inject } from '@angular/core';
import { Router, type CanMatchFn } from '@angular/router';
import { firstValueFrom } from 'rxjs';

import { ApiService } from '../services/api.service';
import { CapabilitiesService } from '../services/capabilities.service';

export const projectsGuard: CanMatchFn = async () => {
  const router = inject(Router);
  const known = inject(CapabilitiesService).capabilities().projects;
  if (known) {
    return known.available ? true : router.createUrlTree(['/']);
  }
  try {
    const caps = await firstValueFrom(inject(ApiService).getCapabilities());
    if (caps.projects?.available === true) {
      return true;
    }
  } catch {
    // Unreachable gateway: the chat shows the offline banner.
  }
  return router.createUrlTree(['/']);
};
