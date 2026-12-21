/**
 * UploadsModule — uploads into the shared documents folder (ADR 0020, #251):
 * UploadsService, UploadsController (/api/uploads/**) and its guards.
 *
 * From ProjectsModule: ProjectsService (enabled, the size cap), ProjectsAgentClient (the agent's
 * /uploads routes, behind the projects token), the upload limit interceptor's service, and the
 * shared memory budget of uploads in flight (UploadMemoryInterceptor, #386). From
 * IndexStatusModule: IndexStatusClient (whether the agent reports a writable documents folder,
 * for the capability). The `uploads` repository comes from the global PersistenceModule,
 * AdminSessionService (the mode and the admin cookie, for RoleGuard) from the global
 * SettingsModule. UploadsService is exported for the capabilities route.
 */

import { Module } from '@nestjs/common';
import { ConfigModule } from '@nestjs/config';

import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';
import { IndexStatusModule } from '../index-status/index-status.module';
import { ProjectsModule } from '../projects/projects.module';

import { UploadsController } from './uploads.controller';
import { UploadsAdminGuard } from './uploads.guards';
import { UploadsService } from './uploads.service';

@Module({
  imports: [ConfigModule, ProjectsModule, IndexStatusModule],
  controllers: [UploadsController],
  providers: [UploadsService, UploadsAdminGuard, RoleGuard, TrustedRequestGuard],
  exports: [UploadsService],
})
export class UploadsModule {}
