/**
 * Test helper: boots an in-memory better-sqlite3 DataSource with the
 * entity schema. Used by threads.service.spec.ts and friends so unit
 * tests don't touch the on-disk threads.db.
 *
 * NOTE: this module is imported only from *.spec.ts files. Production
 * code must not import it.
 */

import { DataSource } from 'typeorm';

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

export async function createInMemoryDataSource(): Promise<DataSource> {
  const ds = new DataSource({
    type: 'better-sqlite3',
    database: ':memory:',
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
    synchronize: true, // tests only — production uses migrations
    logging: false,
  });
  await ds.initialize();
  return ds;
}
