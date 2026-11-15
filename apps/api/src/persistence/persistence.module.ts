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

import { existsSync, mkdirSync } from 'node:fs';
import { dirname } from 'node:path';
import { DynamicModule, Global, Logger, Module, OnApplicationShutdown } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { DataSource, ObjectLiteral, Repository } from 'typeorm';

import type { PersistenceConfig, PolderConfig } from '../config/configuration';

import { buildDataSourceOptions, resolveDatabasePath } from './data-source-options';
import { UserEntity } from './entities/user.entity';
import { ThreadEntity } from './entities/thread.entity';
import { MessageEntity } from './entities/message.entity';
import { AccessRoleEntity } from './entities/access-role.entity';
import { AccessAuditEntity } from './entities/access-audit.entity';
import { AppSettingEntity } from './entities/app-setting.entity';

export const DATA_SOURCE = Symbol('POLDER_DATA_SOURCE');
export const USER_REPOSITORY = Symbol('POLDER_USER_REPOSITORY');
export const THREAD_REPOSITORY = Symbol('POLDER_THREAD_REPOSITORY');
export const MESSAGE_REPOSITORY = Symbol('POLDER_MESSAGE_REPOSITORY');
/** Roles and permissions. */
export const ACCESS_ROLE_REPOSITORY = Symbol('POLDER_ACCESS_ROLE_REPOSITORY');
export const ACCESS_AUDIT_REPOSITORY = Symbol('POLDER_ACCESS_AUDIT_REPOSITORY');
/** Runtime settings (ADR 0011). */
export const APP_SETTING_REPOSITORY = Symbol('POLDER_APP_SETTING_REPOSITORY');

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

            if (!existsSync(dbPath)) {
              if (!autoMigrate) {
                throw new Error(
                  `threads database missing at ${dbPath}: run ` +
                    `\`pnpm --filter @polder-ai/api migration:run\` to create it ` +
                    `(parent directory: ${dirname(dbPath)}), or set persistence.autoMigrate: true`,
                );
              }
              // autoMigrate creates the SQLite file through the migration runner
              // below; just ensure the directory exists so better-sqlite3 can
              // open the file.
              mkdirSync(dirname(dbPath), { recursive: true });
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
      ],
      exports: [
        DATA_SOURCE,
        USER_REPOSITORY,
        THREAD_REPOSITORY,
        MESSAGE_REPOSITORY,
        ACCESS_ROLE_REPOSITORY,
        ACCESS_AUDIT_REPOSITORY,
        APP_SETTING_REPOSITORY,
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
      ],
      exports: [
        DATA_SOURCE,
        USER_REPOSITORY,
        THREAD_REPOSITORY,
        MESSAGE_REPOSITORY,
        ACCESS_ROLE_REPOSITORY,
        ACCESS_AUDIT_REPOSITORY,
        APP_SETTING_REPOSITORY,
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
