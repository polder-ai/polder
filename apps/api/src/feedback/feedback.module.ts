/**
 * FeedbackModule: ratings of answers (#299, ADR 0031).
 *
 * Always loaded, also while `feedback.enabled` is off: the setting can change without a restart,
 * and the ratings of a deleted chat go either way. SettingsService and AdminSessionService come
 * from the global SettingsModule, the repositories from the global PersistenceModule.
 */

import { Module } from '@nestjs/common';

import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';
import { ThreadsModule } from '../threads/threads.module';

import {
  FeedbackAdminController,
  FeedbackEnabledGuard,
  MessageFeedbackController,
} from './feedback.controller';
import { FeedbackService } from './feedback.service';

@Module({
  imports: [ThreadsModule],
  controllers: [MessageFeedbackController, FeedbackAdminController],
  providers: [FeedbackService, FeedbackEnabledGuard, TrustedRequestGuard, JsonBodyGuard, RoleGuard],
})
export class FeedbackModule {}
