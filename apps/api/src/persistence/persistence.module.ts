/**
 * Persistence module: wires the TypeORM DataSource as a NestJS provider
 * and exposes per-entity repositories under stable injection tokens. We do
 * not depend on `@nestjs/typeorm` here to keep the dependency surface
 * minimal; raw `Repository<T>` instances are sufficient.
 *
 * Startup self-check: when the configured DB file is missing on disk we
 * fail fast with a clear instruction to run the migration script.
 * Tests inject an in-memory DataSource via `forTesting()` to bypass this.
 */

import { existsSync, mkdirSync, statSync } from 'node:fs';
import { dirname, win32 } from 'node:path';
import { DynamicModule, Global, Logger, Module, OnApplicationShutdown } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { DataSource, ObjectLiteral, Repository } from 'typeorm';

import {
  ADMINISTRATORS_SID,
  CREATOR_OWNER_SID,
  type RunProgram,
  SYSTEM_SID,
  daclGrantsOthersOf,
  restrictToOwner,
  runWithoutShell,
  windowsUser,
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
            if (dbPath !== ':memory:') {
              // autoMigrate creates the SQLite file through the migration runner
              // below; this creates its folder private when it is missing (so
              // better-sqlite3 can open the file), and warns when an existing
              // folder is open to others.
              ensurePrivateDataDir(dirname(dbPath));
            }

            const ds = new DataSource(buildDataSourceOptions());
            await ds.initialize();

            if (autoMigrate) {
              try {
                const applied = await ds.runMigrations({ transaction: 'each' });
                if (applied.length === 0) {
                  logger.log('no pending migrations');
                } else {
                  logger.log(
                    `applied ${applied.length} migration(s): ` +
                      applied.map((m) => m.name).join(', '),
                  );
                }
              } catch (err) {
                const message = err instanceof Error ? err.message : String(err);
                logger.error(`auto-migration failed: ${message}`);
                throw err;
              }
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

/**
 * Creates the database's folder (and missing parents) readable by the current user only: mode
 * 0700 on POSIX, and on Windows, when the folder is new, an access list that grants only this
 * user (inherited by the files created in it), set with icacls like the admin token's folder. A
 * failing icacls is a warning, not a crash.
 *
 * A folder that already exists is never changed, only checked: a warning when others may read
 * it (POSIX: group or other bits; Windows: an allow entry for an account other than this user,
 * SYSTEM, Administrators or CREATOR OWNER, read with `icacls /save`), or when that cannot be read.
 * icacls always gets the absolute path (`win32.resolve`), never a relative one it would read
 * against its own working directory or as an option.
 */
export function ensurePrivateDataDir(
  dir: string,
  platform: NodeJS.Platform = process.platform,
  env: NodeJS.ProcessEnv = process.env,
  run: RunProgram = runWithoutShell,
): void {
  const created = mkdirSync(dir, { recursive: true, mode: 0o700 });
  const warn = (message: string): void => logger.warn(message);
  if (platform !== 'win32') {
    if (created === undefined && (statSync(dir).mode & 0o077) !== 0) {
      warn(
        `data folder ${dir} can be read by other users (mode ` +
          `${(statSync(dir).mode & 0o777).toString(8)}); limit it with \`chmod 700 ${dir}\``,
      );
    }
    return;
  }
  const user = windowsUser(env, run);
  const absolute = win32.resolve(dir);
  if (created !== undefined) {
    restrictToOwner(absolute, '(OI)(CI)F', env, run, warn, user?.sid ?? null);
    return;
  }
  // SYSTEM and Administrators can read every file anyway; CREATOR OWNER only names whoever
  // creates a file. The default per-user folder grants exactly those, so it gives no warning.
  const grantsOthers = daclGrantsOthersOf(absolute, user, env, run, [
    SYSTEM_SID,
    ADMINISTRATORS_SID,
    CREATOR_OWNER_SID,
  ]);
  if (grantsOthers === null) {
    warn(`could not read the permissions of data folder ${dir} (whoami or icacls failed)`);
  } else if (grantsOthers) {
    warn(
      `data folder ${dir} can be read by other accounts; limit it to your account ` +
        '(Properties > Security, or icacls)',
    );
  }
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
