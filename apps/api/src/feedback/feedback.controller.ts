/**
 * The feedback routes (#299, ADR 0031). Every one but the user's own DELETE answers 404
 * `feedback_disabled` while `feedback.enabled` is off, before anything else is checked
 * (FeedbackEnabledGuard). Taking a rating back is always possible: the ratings stay when feedback
 * is turned off.
 *
 *   - PUT, DELETE /api/threads/:threadId/messages/:messageId/feedback: the caller's own rating
 *     of a stored answer; 404 `feedback_message_not_found` for anybody else's. An incognito
 *     answer has no thread, so there is nothing to rate.
 *   - GET /api/feedback, POST /api/feedback/export, DELETE /api/feedback/:id: administrators,
 *     behind the guards of the settings routes. Shared ratings only, without who gave them.
 */

import {
  Body,
  type CanActivate,
  Controller,
  Delete,
  Get,
  Header,
  HttpCode,
  Injectable,
  Param,
  Post,
  Put,
  Query,
  UseGuards,
} from '@nestjs/common';
import type {
  FeedbackExport,
  FeedbackListResponse,
  MessageFeedback,
} from '@polder-ai/shared-types';

import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RequireAdmin } from '../auth/required-group.decorator';
import { RoleGuard } from '../auth/role.guard';
import { CurrentUser } from '../identity/current-user.decorator';

import { parseCursor, parseExportRequest, parseMessageFeedback } from './feedback.dto';
import { FeedbackService } from './feedback.service';

@Injectable()
export class FeedbackEnabledGuard implements CanActivate {
  constructor(private readonly feedback: FeedbackService) {}

  canActivate(): boolean {
    this.feedback.assertEnabled();
    return true;
  }
}

@Controller('api/threads/:threadId/messages/:messageId/feedback')
export class MessageFeedbackController {
  constructor(private readonly feedback: FeedbackService) {}

  @Put()
  @UseGuards(FeedbackEnabledGuard, JsonBodyGuard)
  @Header('Cache-Control', 'no-store')
  rate(
    @CurrentUser() userId: string,
    @Param('threadId') threadId: string,
    @Param('messageId') messageId: string,
    @Body() body: unknown,
  ): Promise<MessageFeedback> {
    return this.feedback.rate(userId, threadId, messageId, parseMessageFeedback(body));
  }

  @Delete()
  @UseGuards(JsonBodyGuard)
  @HttpCode(204)
  clear(
    @CurrentUser() userId: string,
    @Param('threadId') threadId: string,
    @Param('messageId') messageId: string,
  ): Promise<void> {
    return this.feedback.clear(userId, threadId, messageId);
  }
}

@Controller('api/feedback')
@UseGuards(FeedbackEnabledGuard, TrustedRequestGuard, RoleGuard, JsonBodyGuard)
@RequireAdmin()
export class FeedbackAdminController {
  constructor(private readonly feedback: FeedbackService) {}

  @Get()
  @Header('Cache-Control', 'no-store')
  list(@Query('cursor') cursor: unknown): Promise<FeedbackListResponse> {
    return this.feedback.list(parseCursor(cursor));
  }

  @Post('export')
  @HttpCode(200)
  @Header('Cache-Control', 'no-store')
  export(@Body() body: unknown): Promise<FeedbackExport> {
    return this.feedback.export(parseExportRequest(body));
  }

  @Delete(':id')
  @HttpCode(204)
  withdraw(@Param('id') id: string): Promise<void> {
    return this.feedback.withdraw(id);
  }
}
