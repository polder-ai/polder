/**
 * AppSetting: one runtime-settings override (ADR 0011). The key is one of APP_SETTING_KEYS
 * (shared-types), the value its JSON encoding. A key without a row takes its value from
 * polder.yaml, else the code default (settings/settings.service.ts).
 *
 * Holds product branding, the assistant persona and the platform language only: never
 * question or answer text, and nothing secret.
 */

import { Column, Entity, PrimaryColumn } from 'typeorm';

@Entity({ name: 'app_settings' })
export class AppSettingEntity {
  @PrimaryColumn({ type: 'text' })
  key!: string;

  /** JSON-encoded value, e.g. `"Polder AI"`. */
  @Column({ type: 'text' })
  value!: string;

  /** Epoch ms. */
  @Column({ type: 'integer', name: 'updated_at' })
  updatedAt!: number;

  /** The admin who set it: OIDC `sub`, or the anonymous user id in single-user mode. */
  @Column({ type: 'text', name: 'updated_by' })
  updatedBy!: string;
}
