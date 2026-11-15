/**
 * AccessAuditLog: append-only trail of every roles-and-permissions change.
 * Written in the same transaction as the change it records, with full
 * before/after snapshots as JSON. There is no API to change or delete a row.
 *
 * Holds admin identities and policy (or runtime-settings) snapshots only —
 * never question or answer text. Denials are not stored here; they go to the log as a warning.
 */

import { Column, Entity, Index, PrimaryColumn } from 'typeorm';
import type { AccessAuditAction } from '@polder-ai/shared-types';

/**
 * What a row is about. `settings` rows record runtime-settings changes
 * (SettingsService). Databases upgraded from an older release may also
 * hold rows with target_type 'model' (the removed external-model catalog).
 * Both stay in the table but are not listed (AccessAuditService.page).
 */
export type AccessAuditTargetType = 'role' | 'import' | 'settings';

/** Actions of the rows the access change log does not list. */
export type SettingsAuditAction = 'settings.updated';

@Entity({ name: 'access_audit_log' })
@Index('idx_access_audit_created', ['createdAt'])
@Index('idx_access_audit_target', ['targetId', 'createdAt'])
export class AccessAuditEntity {
  /** uuid v4. */
  @PrimaryColumn({ type: 'text' })
  id!: string;

  /** Epoch ms. */
  @Column({ type: 'integer', name: 'created_at' })
  createdAt!: number;

  /** OIDC `sub`, or 'system' for the seed and migrations. */
  @Column({ type: 'text', name: 'actor_sub' })
  actorSub!: string;

  /** preferred_username; '' for the seed. */
  @Column({ type: 'text', name: 'actor_name', default: '' })
  actorName!: string;

  @Column({ type: 'text' })
  action!: AccessAuditAction | SettingsAuditAction;

  @Column({ type: 'text', name: 'target_type' })
  targetType!: AccessAuditTargetType;

  /** Role id; '' for an import and for settings. */
  @Column({ type: 'text', name: 'target_id', default: '' })
  targetId!: string;

  /** Role label at the time; '' for an import; the changed keys for settings. */
  @Column({ type: 'text', name: 'target_label', default: '' })
  targetLabel!: string;

  /** JSON snapshot before the change; '' when there was none (create, seed). */
  @Column({ type: 'text', name: 'before_json', default: '' })
  beforeJson!: string;

  /** JSON snapshot after the change; '' when there is none (delete). */
  @Column({ type: 'text', name: 'after_json', default: '' })
  afterJson!: string;

  @Column({ type: 'text', name: 'request_id', default: '' })
  requestId!: string;
}
