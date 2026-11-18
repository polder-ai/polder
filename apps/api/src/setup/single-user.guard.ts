/**
 * SingleUserGuard: the setup routes exist in single-user mode only (sign-in off, ADR 0011).
 * Under OIDC it answers 404 before any other guard, for everyone, as /admin/claim does: a
 * deployment with an identity provider is set up by its operators, not through the wizard.
 */

import { CanActivate, Injectable, NotFoundException } from '@nestjs/common';

import { AdminSessionService } from '../admin/admin-session.service';

@Injectable()
export class SingleUserGuard implements CanActivate {
  constructor(private readonly sessions: AdminSessionService) {}

  canActivate(): boolean {
    if (this.sessions.mode !== 'single-user') throw new NotFoundException();
    return true;
  }
}
