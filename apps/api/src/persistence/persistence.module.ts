/**
 * Persistence module: wires the TypeORM DataSource as a NestJS provider
 * and exposes per-entity repositories under stable injection tokens. We do
 * not depend on `@nestjs/typeorm` here to keep the dependency surface
 * minimal; raw `Repository<T>` instances are sufficient.
 *
 * Startup self-check: when the configured DB file is missing on disk we
 * fail fast with a clear instruction to run the migration script. A database that a newer version
 * used is refused, and one with pending migrations is copied first (migration-copy.ts).
 * Tests inject an in-memory DataSource via `forTesting()` to bypass this.
 */

import { existsSync, mkdirSync, statSync } from 'node:fs';
import { dirname } from 'node:path';
import { DynamicModule, Global, Logger, Module, OnApplicationShutdown } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { DataSource, ObjectLiteral, Repository } from 'typeorm';

import {
  type RunProgram,
  type WindowsAccount,
  checkDataFolder,
  createDataFolder,
  pathExists,
  runWithoutShell,
} from '../admin/admin-token';
import type { PersistenceConfig, PolderConfig } from '../config/configuration';

import { buildDataSourceOptions, resolveDatabasePath } from './data-source-options';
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
import { migrateDatabase } from './migration-copy';

export const DATA_SOURCE = Symbol('POLDER_DATA_SOURCE');
export const USER_REPOSITORY = Symbol('POLDER_USER_REPOSITORY');
export const THREAD_REPOSITORY = Symbol('POLDER_THREAD_REPOSITORY');
export const MESSAGE_REPOSITORY = Symbol('POLDER_MESSAGE_REPOSITORY');
/** Roles and permissions. */
export const ACCESS_ROLE_REPOSITORY = Symbol('POLDER_ACCESS_ROLE_REPOSITORY');
export const ACCESS_AUDIT_REPOSITORY = Symbol('POLDER_ACCESS_AUDIT_REPOSITORY');
/** Runtime settings (ADR 0011). */
export const APP_SETTING_REPOSITORY = Symbol('POLDER_APP_SETTING_REPOSITORY');
/** Projects (ADR 0017). */
export const PROJECT_REPOSITORY = Symbol('POLDER_PROJECT_REPOSITORY');
export const PROJECT_DOCUMENT_REPOSITORY = Symbol('POLDER_PROJECT_DOCUMENT_REPOSITORY');
/** Uploads into the shared documents folder (ADR 0020). */
export const UPLOAD_REPOSITORY = Symbol('POLDER_UPLOAD_REPOSITORY');
/** Ratings of answers (ADR 0031). */
export const FEEDBACK_REPOSITORY = Symbol('POLDER_FEEDBACK_REPOSITORY');

const logger = new Logger('Persistence');

@Global()
@Module({})
export class PersistenceModule implements OnApplicationShutdown {
  static forRoot(): DynamicModule {
    return {
      module: PersistenceModule,
      providers: [
        {
          provide: DATA_SOURCE,
          inject: [ConfigService],
          useFactory: async (cfg: ConfigService): Promise<DataSource> => {
            const threads = cfg.get<PolderConfig['threads']>('threads');
            const persistence = cfg.get<PersistenceConfig>('persistence');
            const root = cfg.get<PolderConfig['root']>('root');
            const autoMigrate = persistence?.autoMigrate !== false;
            const dbPath = resolveDatabasePath(threads?.databasePath ?? 'data/threads.db', root);

            if (!existsSync(dbPath) && !autoMigrate) {
              throw new Error(
                `threads database missing at ${dbPath}: run ` +
                  `\`pnpm --filter @polder-ai/api migration:run\` to create it ` +
                  `(parent directory: ${dirname(dbPath)}), or set persistence.autoMigrate: true`,
              );
            }
            const makeFolder = (dir: string): void =>
              ensurePrivateDataDir(
                dir,
                process.platform,
                process.env,
                runWithoutShell,
                persistence?.allowUnlimitedDataFolder === true,
              );
            // autoMigrate creates the SQLite file through the migration runner below; this
            // creates its folder private when it is missing (so better-sqlite3 can open the
            // file), and warns when an existing folder is open to others. On Windows it throws
            // when a new folder cannot be made private, unless
            // persistence.allowUnlimitedDataFolder.
            if (dbPath !== ':memory:') makeFolder(dirname(dbPath));

            const ds = new DataSource(buildDataSourceOptions());
            await ds.initialize();
            try {
              // Refuses a database of a newer version, and copies the database before a
              // migration (migration-copy.ts, #536).
              await migrateDatabase(ds, {
                dbPath,
                autoMigrate,
                makeFolder,
                log: (message) => logger.log(message),
                warn: (message) => logger.warn(message),
              });
            } catch (err) {
              logger.error(err instanceof Error ? err.message : String(err));
              await ds.destroy();
              throw err;
            }

            return ds;
          },
        },
        repositoryProvider(USER_REPOSITORY, UserEntity),
        repositoryProvider(THREAD_REPOSITORY, ThreadEntity),
        repositoryProvider(MESSAGE_REPOSITORY, MessageEntity),
        repositoryProvider(ACCESS_ROLE_REPOSITORY, AccessRoleEntity),
        repositoryProvider(ACCESS_AUDIT_REPOSITORY, AccessAuditEntity),
        repositoryProvider(APP_SETTING_REPOSITORY, AppSettingEntity),
        repositoryProvider(PROJECT_REPOSITORY, ProjectEntity),
        repositoryProvider(PROJECT_DOCUMENT_REPOSITORY, ProjectDocumentEntity),
        repositoryProvider(UPLOAD_REPOSITORY, UploadEntity),
        repositoryProvider(FEEDBACK_REPOSITORY, MessageFeedbackEntity),
      ],
      exports: [
        DATA_SOURCE,
        USER_REPOSITORY,
        THREAD_REPOSITORY,
        MESSAGE_REPOSITORY,
        ACCESS_ROLE_REPOSITORY,
        ACCESS_AUDIT_REPOSITORY,
        APP_SETTING_REPOSITORY,
        PROJECT_REPOSITORY,
        PROJECT_DOCUMENT_REPOSITORY,
        UPLOAD_REPOSITORY,
        FEEDBACK_REPOSITORY,
      ],
    };
  }

  /**
   * Test-only entry point: accepts an already-initialized DataSource. Used
   * by chat-stream.threads.spec.ts and threads.service.spec.ts to drive an
   * in-memory SQLite without touching the file system.
   */
  static forTesting(dataSource: DataSource): DynamicModule {
    return {
      module: PersistenceModule,
      providers: [
        { provide: DATA_SOURCE, useValue: dataSource },
        repositoryProvider(USER_REPOSITORY, UserEntity),
        repositoryProvider(THREAD_REPOSITORY, ThreadEntity),
        repositoryProvider(MESSAGE_REPOSITORY, MessageEntity),
        repositoryProvider(ACCESS_ROLE_REPOSITORY, AccessRoleEntity),
        repositoryProvider(ACCESS_AUDIT_REPOSITORY, AccessAuditEntity),
        repositoryProvider(APP_SETTING_REPOSITORY, AppSettingEntity),
        repositoryProvider(PROJECT_REPOSITORY, ProjectEntity),
        repositoryProvider(PROJECT_DOCUMENT_REPOSITORY, ProjectDocumentEntity),
        repositoryProvider(UPLOAD_REPOSITORY, UploadEntity),
        repositoryProvider(FEEDBACK_REPOSITORY, MessageFeedbackEntity),
      ],
      exports: [
        DATA_SOURCE,
        USER_REPOSITORY,
        THREAD_REPOSITORY,
        MESSAGE_REPOSITORY,
        ACCESS_ROLE_REPOSITORY,
        ACCESS_AUDIT_REPOSITORY,
        APP_SETTING_REPOSITORY,
        PROJECT_REPOSITORY,
        PROJECT_DOCUMENT_REPOSITORY,
        UPLOAD_REPOSITORY,
        FEEDBACK_REPOSITORY,
      ],
    };
  }

  constructor() {
    logger.debug('PersistenceModule constructed');
  }

  async onApplicationShutdown(): Promise<void> {
    // The DataSource is closed by Nest when the DI container disposes it,
    // but we keep this hook for symmetry / future hardening.
  }
}

/** The setting that lets the database open in a new folder that could not be made private. */
export const ALLOW_UNLIMITED_DATA_FOLDER = 'persistence.allowUnlimitedDataFolder';
/** Its environment variable (configuration.ts: POLDER_<SECTION>_<KEY>). */
export const ALLOW_UNLIMITED_DATA_FOLDER_ENV = 'POLDER_PERSISTENCE_ALLOW_UNLIMITED_DATA_FOLDER';

/**
 * Creates the database's folder (and missing parents) readable by the current user only: mode
 * 0700 on POSIX, and on Windows private from the moment it exists, created by Polder's own Python
 * (createDataFolder: `polder_sdk.winacl mkdir`, one process; owner the user, a protected access
 * list that grants only the user, inherited by the files created in it).
 *
 * A folder that already exists is never changed, only checked: a warning when others may read
 * it (POSIX: group or other bits; Windows, checkDataFolder: `SECURITY:` when it belongs to another
 * account, when a link or junction at its place belongs to another account, when an allow entry
 * names an account other than this user, SYSTEM, Administrators or CREATOR OWNER, decided by SID
 * by `polder_sdk.winacl folder`, or when that cannot be read, also when POLDER_PYTHON is not set).
 *
 * Windows, fail closed: when the folder is missing and cannot be created private (no usable
 * POLDER_PYTHON, as in `pnpm --filter @polder-ai/api dev` without it; Polder's Python failing; a
 * file system without permissions), this throws, and the database is not opened, unless
 * `allowUnlimited` (persistence.allowUnlimitedDataFolder): then Node.js creates the folder, which
 * keeps the permissions of the folder above, with a `SECURITY:` warning. An earlier gateway, which
 * limited a new folder with another tool whatever its environment, never stopped here.
 */
export function ensurePrivateDataDir(
  dir: string,
  platform: NodeJS.Platform = process.platform,
  env: NodeJS.ProcessEnv = process.env,
  run: RunProgram = runWithoutShell,
  allowUnlimited = false,
): void {
  const warn = (message: string): void => logger.warn(message);
  if (platform !== 'win32') {
    const created = mkdirSync(dir, { recursive: true, mode: 0o700 });
    if (created === undefined && (statSync(dir).mode & 0o077) !== 0) {
      warn(
        `data folder ${dir} can be read by other users (mode ` +
          `${(statSync(dir).mode & 0o777).toString(8)}); limit it with \`chmod 700 ${dir}\``,
      );
    }
    return;
  }
  // One account for the checks of this folder: every answer must name the same.
  const account: WindowsAccount = { sid: null };
  const made = pathExists(dir) ? 'exists' : createDataFolder(dir, env, run, warn, account);
  if (made === 'exists') {
    // SYSTEM and Administrators can read every file anyway; CREATOR OWNER only names whoever
    // creates a file. The default per-user folder grants exactly those, so it gives no warning.
    checkDataFolder(dir, env, run, warn, account);
    return;
  }
  if (made === 'created') return;
  if (!allowUnlimited) {
    throw new Error(
      `SECURITY: the threads database is not opened: its new folder ${dir} could not be made ` +
        'private to your account (see the warning before). Start Polder with `polder start`, ' +
        "or set POLDER_PYTHON to Polder's Python (on Windows, the python.exe of its virtual " +
        `environment) for a development start; or set ${ALLOW_UNLIMITED_DATA_FOLDER}: true ` +
        `(${ALLOW_UNLIMITED_DATA_FOLDER_ENV}=true) to use a folder with the permissions of the ` +
        'folder above',
    );
  }
  mkdirSync(dir, { recursive: true });
  warn(
    `SECURITY: data folder ${dir} keeps the permissions of the folder above, and the threads ` +
      `database is opened there anyway (${ALLOW_UNLIMITED_DATA_FOLDER} is true)`,
  );
}

function repositoryProvider<T extends ObjectLiteral>(
  token: symbol,
  entity: { new (): T },
): {
  provide: symbol;
  inject: symbol[];
  useFactory: (ds: DataSource) => Repository<T>;
} {
  return {
    provide: token,
    inject: [DATA_SOURCE],
    useFactory: (ds: DataSource): Repository<T> => ds.getRepository(entity),
  };
}
