/**
 * The TypeORM DataSource options for Polder's local-first SQLite database,
 * shared by the TypeORM CLI entry point (data-source.ts) and the Nest
 * PersistenceModule.
 *
 * Kept apart from data-source.ts on purpose: that file instantiates a
 * DataSource at module load for the CLI, which reads the platform config. Importing
 * the options from here loads nothing until buildDataSourceOptions() is
 * called, so specs that only need the repository tokens do not need a
 * config file on disk.
 */

import 'reflect-metadata';
import { isAbsolute, resolve } from 'node:path';
import type { DataSourceOptions } from 'typeorm';

import { loadConfig } from '../config/configuration';
import { projectRoot } from '../config/platform-config';

import { UserEntity } from './entities/user.entity';
import { ThreadEntity } from './entities/thread.entity';
import { MessageEntity } from './entities/message.entity';
import { AccessRoleEntity } from './entities/access-role.entity';
import { AccessAuditEntity } from './entities/access-audit.entity';
import { AppSettingEntity } from './entities/app-setting.entity';
import { ProjectEntity } from './entities/project.entity';
import { ProjectDocumentEntity } from './entities/project-document.entity';
import { UploadEntity } from './entities/upload.entity';
import { MessageFeedbackEntity } from './entities/message-feedback.entity';
import { Initial0000011700000000000 } from './migrations/000001-initial';
import { Specials0000021700000000000 } from './migrations/000002-specials';
import { PepperVersioning0000031700000000000 } from './migrations/000003-pepper-versioning';
import { ContentFilterBlocks0000041700000000000 } from './migrations/000004-content-filter-blocks';
import { MessageInterrupted0000051700000000000 } from './migrations/000005-message-interrupted';
import { AccessControl0000061700000000000 } from './migrations/000006-access-control';
import { ModelCatalog0000071700000000000 } from './migrations/000007-model-catalog';
import { EnglishRoleLabels0000081700000000000 } from './migrations/000008-english-role-labels';
import { MessageUncited0000091700000000000 } from './migrations/000009-message-uncited';
import { AppSettings0000101700000000000 } from './migrations/000010-app-settings';
import { DropLegacyTables0000111700000000000 } from './migrations/000011-drop-legacy-tables';
import { Projects0000121700000000000 } from './migrations/000012-projects';
import { Uploads0000131700000000000 } from './migrations/000013-uploads';
import { ProjectInbox0000141700000000000 } from './migrations/000014-project-inbox';
import { ProjectConversation0000151700000000000 } from './migrations/000015-project-conversation';
import { MessageAskOptions0000161700000000000 } from './migrations/000016-message-ask-options';
import { MessageFeedback0000171700000000000 } from './migrations/000017-message-feedback';

/**
 * Resolve a database path against the project root (the same root the config loader uses:
 * POLDER_ROOT, else the nearest ancestor of the working directory with a root marker). The
 * loader already hands out absolute paths; this is for callers with a raw value.
 */
export function resolveDatabasePath(path: string, root: string = projectRoot()): string {
  return path === ':memory:' || isAbsolute(path) ? path : resolve(root, path);
}

/**
 * The migration chain, oldest first. Never remove or renumber an entry: the `migrations` table
 * of every database records these names. A migration whose work is no longer needed keeps its
 * slot with an empty `up()`, and 000011 drops the tables older versions of them created.
 */
export const MIGRATIONS = [
  Initial0000011700000000000,
  Specials0000021700000000000,
  PepperVersioning0000031700000000000,
  ContentFilterBlocks0000041700000000000,
  MessageInterrupted0000051700000000000,
  AccessControl0000061700000000000,
  ModelCatalog0000071700000000000,
  EnglishRoleLabels0000081700000000000,
  MessageUncited0000091700000000000,
  AppSettings0000101700000000000,
  DropLegacyTables0000111700000000000,
  Projects0000121700000000000,
  Uploads0000131700000000000,
  ProjectInbox0000141700000000000,
  ProjectConversation0000151700000000000,
  MessageAskOptions0000161700000000000,
  MessageFeedback0000171700000000000,
] as const;

export function buildDataSourceOptions(overrides?: Partial<DataSourceOptions>): DataSourceOptions {
  const cfg = loadConfig();
  const dbPath = resolveDatabasePath(cfg.threads.databasePath, cfg.root);
  return {
    type: 'better-sqlite3',
    database: dbPath,
    entities: [
      UserEntity,
      ThreadEntity,
      MessageEntity,
      AccessRoleEntity,
      AccessAuditEntity,
      AppSettingEntity,
      ProjectEntity,
      ProjectDocumentEntity,
      UploadEntity,
      MessageFeedbackEntity,
    ],
    migrations: [...MIGRATIONS],
    migrationsRun: false,
    synchronize: false,
    logging: false,
    ...overrides,
  } as DataSourceOptions;
}
