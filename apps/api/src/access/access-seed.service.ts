/**
 * AccessSeedService — writes the two system roles at boot when they are
 * missing, so the policy starts out as exactly the pre-RBAC behavior:
 *
 *   - Administrator (admin): all sources ('all') and every feature;
 *   - Standard (default): every enabled agent, localChat + documents.
 *
 * Runs on every boot, also with access.enabled false, so an admin can prepare
 * roles before the switch is flipped. Idempotent and in one transaction, one
 * `seed` audit row per inserted role; an existing row is never changed, not
 * even when the configuration changes later, with one exception: a Standard
 * role the seed wrote without any source (no agent was enabled at the time,
 * e.g. on a first boot before the agents were installed) and that nobody has
 * edited since (version 1, written by `system`) gets the agents enabled now,
 * with a `role.updated` audit row by `system`. Otherwise it would lock every
 * user out of local chat once agents appear, until an admin edits it.
 *
 * A failure is logged, not fatal: while the flag is off nothing reads these
 * rows, and with the flag on the policy service fails closed (admins
 * excepted).
 */

import { randomUUID } from 'node:crypto';
import { Inject, Injectable, Logger, OnApplicationBootstrap } from '@nestjs/common';
import { DataSource } from 'typeorm';
import type { AccessRole, AccessRoleKind } from '@polder-ai/shared-types';

import { DATA_SOURCE } from '../persistence/persistence.module';

import { AccessAuditService } from './access-audit.service';
import { AccessPolicyService } from './access-policy.service';
import { ADMIN_ROLE_LABEL, DEFAULT_ROLE_LABEL } from './access-resolver';
import { ACCESS_SETTINGS } from './access.settings';
import type { AccessSettings } from './access.settings';
import { runAccessTransaction } from './access-store';
import { SYSTEM_ACTOR } from './access.types';

/** The seed rows for `settings`. */
export function seedRoles(
  settings: AccessSettings,
  now: number,
): Record<'admin' | 'default', AccessRole> {
  const base = {
    groupName: null,
    description: '',
    enabled: true,
    version: 1,
    createdAt: now,
    updatedAt: now,
    updatedBy: SYSTEM_ACTOR.sub,
  };
  return {
    admin: {
      ...base,
      id: randomUUID(),
      kind: 'admin',
      label: ADMIN_ROLE_LABEL,
      sources: 'all',
      features: { localChat: true, documents: true },
    },
    default: {
      ...base,
      id: randomUUID(),
      kind: 'default',
      label: DEFAULT_ROLE_LABEL,
      sources: [...settings.agents],
      features: { localChat: true, documents: true },
    },
  };
}

/** A Standard role exactly as the seed wrote it while no agent was enabled. */
function isUntouchedEmptySeed(role: AccessRole): boolean {
  return (
    role.kind === 'default' &&
    role.version === 1 &&
    role.updatedBy === SYSTEM_ACTOR.sub &&
    Array.isArray(role.sources) &&
    role.sources.length === 0
  );
}

@Injectable()
export class AccessSeedService implements OnApplicationBootstrap {
  private readonly logger = new Logger(AccessSeedService.name);

  constructor(
    @Inject(ACCESS_SETTINGS) private readonly settings: AccessSettings,
    @Inject(DATA_SOURCE) private readonly ds: DataSource,
    private readonly policy: AccessPolicyService,
    private readonly audit: AccessAuditService,
  ) {}

  onApplicationBootstrap(): void {
    try {
      this.seed();
    } catch (err) {
      const reason = err instanceof Error ? err.message : String(err);
      this.logger.error(`access seed failed: ${reason}`);
    }
  }

  /**
   * Inserts the missing system roles, and fills an untouched empty Standard role (see above);
   * returns which kinds were written.
   */
  seed(now: number = Date.now()): AccessRoleKind[] {
    let filled = false;
    const inserted = runAccessTransaction(this.ds, (store) => {
      const roles = store.roles();
      const existing = new Set(roles.map((r) => r.kind));
      const rows = seedRoles(this.settings, now);
      const added: AccessRoleKind[] = [];
      for (const kind of ['admin', 'default'] as const) {
        if (existing.has(kind)) continue;
        const role = rows[kind];
        store.insertRole(role);
        this.audit.record(
          store,
          SYSTEM_ACTOR,
          {
            targetType: 'role',
            action: 'seed',
            target: { id: role.id, label: role.label },
            before: null,
            after: role,
          },
          now,
        );
        added.push(kind);
      }
      const stored = roles.find((r) => r.kind === 'default');
      if (stored && isUntouchedEmptySeed(stored) && this.settings.agents.length > 0) {
        const next: AccessRole = {
          ...stored,
          sources: [...this.settings.agents],
          version: stored.version + 1,
          updatedAt: now,
          updatedBy: SYSTEM_ACTOR.sub,
        };
        if (store.updateRole(next, stored.version)) {
          this.audit.record(
            store,
            SYSTEM_ACTOR,
            {
              targetType: 'role',
              action: 'role.updated',
              target: { id: next.id, label: next.label },
              before: stored,
              after: next,
            },
            now,
          );
          filled = true;
        }
      }
      return added;
    });
    if (inserted.length > 0) {
      this.logger.log(`access: seeded system role(s) ${inserted.join(', ')}`);
    }
    if (filled) {
      this.logger.log(
        `access: gave the untouched Standard role the enabled agents (${this.settings.agents.join(', ')})`,
      );
    }
    if (inserted.length > 0 || filled) this.policy.invalidate();
    return filled ? [...inserted, 'default'] : inserted;
  }
}
