/**
 * English labels for the two system roles.
 *
 * Renames a system role whose label still equals the old value in SYSTEM_ROLE_RENAMES to its
 * English label (the admin label cannot be edited through the API). The seed is keyed by
 * `kind` (one `admin` and one `default` row, enforced by the partial unique index
 * idx_access_roles_system), never by label, so no duplicate role appears.
 *
 * Only a label that still equals the old value is touched, so a default role an admin
 * renamed keeps its name, and a rename is skipped when another role already uses the new label
 * (labels are unique case-insensitively). A renamed row gets version + 1 (so an admin form
 * opened before the upgrade gets a version conflict instead of overwriting it) and one
 * `role.updated` audit row by 'system' with the before/after snapshot.
 *
 * `down()` is a no-op: the old labels carry no meaning the code depends on.
 */

import { randomUUID } from 'node:crypto';

import { MigrationInterface, QueryRunner } from 'typeorm';

/** [kind, label to replace, English label]. */
export const SYSTEM_ROLE_RENAMES: readonly (readonly ['admin' | 'default', string, string])[] = [
  ['admin', 'Beheerder', 'Administrator'],
  ['default', 'Standaard', 'Standard'],
];

interface RoleRow {
  id: string;
  kind: string;
  group_name: string | null;
  label: string;
  description: string;
  enabled: number;
  sources: string;
  features: string;
  version: number;
  created_at: number;
  updated_at: number;
  updated_by: string;
}

/** The audit snapshot of a row, in the shape of the shared AccessRole contract; null if corrupt. */
function snapshot(row: RoleRow): Record<string, unknown> | null {
  let sources: unknown;
  let features: unknown;
  try {
    sources = JSON.parse(row.sources);
    features = JSON.parse(row.features);
  } catch {
    return null;
  }
  if (!features || typeof features !== 'object' || Array.isArray(features)) return null;
  const flags = features as Record<string, unknown>;
  return {
    id: row.id,
    kind: row.kind,
    groupName: null,
    label: row.label,
    description: row.description,
    enabled: true,
    sources,
    features: { localChat: flags['localChat'] === true, documents: flags['documents'] === true },
    version: row.version,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
    updatedBy: row.updated_by,
  };
}

export class EnglishRoleLabels0000081700000000000 implements MigrationInterface {
  name = 'EnglishRoleLabels0000081700000000000';

  async up(queryRunner: QueryRunner): Promise<void> {
    const now = Date.now();
    for (const [kind, oldLabel, newLabel] of SYSTEM_ROLE_RENAMES) {
      const rows: RoleRow[] = await queryRunner.query(
        `SELECT "id", "kind", "group_name", "label", "description", "enabled", "sources",
                "features", "version", "created_at", "updated_at", "updated_by"
           FROM "access_roles" WHERE "kind" = ? AND "label" = ?`,
        [kind, oldLabel],
      );
      const row = rows[0];
      if (!row) continue;
      const [{ taken }]: { taken: number }[] = await queryRunner.query(
        `SELECT COUNT(*) AS "taken" FROM "access_roles" WHERE lower("label") = lower(?) AND "id" <> ?`,
        [newLabel, row.id],
      );
      if (taken > 0) continue;
      const before = snapshot(row);
      if (before === null) continue;

      const after = {
        ...before,
        label: newLabel,
        version: row.version + 1,
        updatedAt: now,
        updatedBy: 'system',
      };
      await queryRunner.query(
        `UPDATE "access_roles" SET "label" = ?, "version" = "version" + 1, "updated_at" = ?,
                "updated_by" = 'system'
          WHERE "id" = ? AND "version" = ?`,
        [newLabel, now, row.id, row.version],
      );
      await queryRunner.query(
        `INSERT INTO "access_audit_log" ("id", "created_at", "actor_sub", "actor_name", "action",
           "target_type", "target_id", "target_label", "before_json", "after_json", "request_id")
         VALUES (?, ?, 'system', '', 'role.updated', 'role', ?, ?, ?, ?, '')`,
        [randomUUID(), now, row.id, newLabel, JSON.stringify(before), JSON.stringify(after)],
      );
    }
  }

  async down(): Promise<void> {
    // Nothing to undo: see the header comment.
  }
}
