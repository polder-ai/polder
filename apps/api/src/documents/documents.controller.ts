/**
 * DocumentsController — proxies the document-tools service under
 * /api/documents/** behind the global AuthGuard + UserThrottlerGuard.
 *
 *   GET  /api/documents/tools      → 60s-cached registry
 *   POST /api/documents/extract    → multipart upload, validated server-side
 *   GET  /api/documents/jobs/:id   → job-status proxy (UUIDv4 only)
 *
 * Filenames are deliberately discarded before the upload reaches the
 * service: it sees a generic blob name and the audit log records sha256 +
 * size only.
 *
 * Errors are ApiErrorBody objects with a `document_*` code (see
 * shared-types), so the web app can show its own text.
 *
 * Roles and permissions: every route
 * needs the `documents` feature (`@RequireFeature` on the class). Its
 * FeatureGuard runs before the FileInterceptor, so a refused upload is never
 * buffered; the refusal is a JSON 403 AccessDeniedBody.
 *
 * The upload shares the gateway's memory budget of uploads in flight with the project routes
 * (#386, `projects.maxUploadMemoryMb`): DocumentUploadMemoryInterceptor reserves the body before
 * multer reads it, with this route's own cap (`documentTools.maxFileSizeMb`, the cap multer
 * enforces) and its two text fields in the framing allowance. It answers 411 `invalid_request`
 * without a Content-Length, 413 `document_too_large` for one above the cap plus the framing, and
 * 503 `upload_busy` when the upload does not fit.
 */

import {
  BadRequestException,
  Body,
  Controller,
  Get,
  HttpException,
  HttpStatus,
  Inject,
  Injectable,
  InternalServerErrorException,
  Logger,
  Param,
  PayloadTooLargeException,
  Post,
  Req,
  ServiceUnavailableException,
  UnsupportedMediaTypeException,
  UploadedFile,
  UseInterceptors,
} from '@nestjs/common';
import { FileInterceptor } from '@nestjs/platform-express';
import type { Request } from 'express';
import type {
  ApiErrorBody,
  ApiErrorCode,
  DocumentExtractResponse,
  DocumentJobStatus,
  DocumentToolsRegistryResponse,
} from '@polder-ai/shared-types';

import { RequireFeature } from '../access/require-feature.decorator';
import { MULTIPART_FRAMING_ALLOWANCE, UploadMemoryInterceptor } from '../projects/upload-budget';
import { CurrentUser } from '../identity/current-user.decorator';
import { requestIdFromHeaders } from '../common/request-context';
import { errorSummary } from '../media/error-summary';
import type { DocumentToolsConfig } from '../config/configuration';

import { DocumentsSidecarHttpError, DocumentsSidecarUnreachableError } from './documents.client';
import { DocumentsService, DocumentValidationError } from './documents.service';
import { DOCUMENT_TOOLS_CONFIG } from './documents.tokens';

/**
 * Subset of multer's `File` shape we actually consume — kept local to avoid
 * pulling in @types/multer just for one field set. `buffer` is populated
 * because we register the FileInterceptor with `storage: undefined`
 * (default = MemoryStorage).
 */
export interface UploadFile {
  fieldname: string;
  originalname: string;
  encoding: string;
  mimetype: string;
  size: number;
  buffer: Buffer;
}

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

/**
 * Multipart limits of POST /api/documents/extract, besides the file size: one file, the two
 * text fields (`tool_id`, `options`) of at most 16 KiB each, three parts in all, and few part
 * headers. Busboy stops parsing at a limit, so a request with thousands of fields or one huge
 * field is refused before it is buffered (multer answers 413 or 400).
 */
export const EXTRACT_MULTIPART_LIMITS = {
  files: 1,
  fields: 2,
  parts: 3,
  fieldSize: 16_384,
  headerPairs: 20,
} as const;

const logger = new Logger('DocumentsController');

/** The file-size cap of POST /api/documents/extract in bytes, read once (resolveFileSizeCap). */
export const EXTRACT_FILE_SIZE_CAP = resolveFileSizeCap();

/**
 * UploadMemoryInterceptor (#386) for POST /api/documents/extract: the route's cap (the one multer
 * enforces), the framing of its three parts including the two text fields, and the route's own
 * 413 code. Bound before the FileInterceptor, so a refused upload is never read.
 */
@Injectable()
export class DocumentUploadMemoryInterceptor extends UploadMemoryInterceptor {
  protected override capBytes(): number {
    return EXTRACT_FILE_SIZE_CAP;
  }

  protected override framingBytes(): number {
    return (
      MULTIPART_FRAMING_ALLOWANCE +
      EXTRACT_MULTIPART_LIMITS.fields * EXTRACT_MULTIPART_LIMITS.fieldSize
    );
  }

  protected override tooLarge(capBytes: number): HttpException {
    const mb = Math.round((capBytes / (1024 * 1024)) * 100) / 100;
    return new PayloadTooLargeException(
      errorBody(413, 'document_too_large', `The file is larger than the allowed ${mb} MB.`),
    );
  }
}

@RequireFeature('documents')
@Controller('api/documents')
export class DocumentsController {
  constructor(
    private readonly service: DocumentsService,
    @Inject(DOCUMENT_TOOLS_CONFIG) private readonly cfg: DocumentToolsConfig,
  ) {}

  @Get('tools')
  async tools(@Req() req: Request): Promise<DocumentToolsRegistryResponse> {
    try {
      return await this.service.listTools(requestIdFromHeaders(req));
    } catch (err) {
      throw mapClientError(err);
    }
  }

  @Post('extract')
  // In this order: the memory budget (#386) reserves the body before multer reads it.
  @UseInterceptors(
    DocumentUploadMemoryInterceptor,
    FileInterceptor('file', {
      limits: {
        ...EXTRACT_MULTIPART_LIMITS,
        // Multer enforces this and surfaces a "File too large" error when
        // exceeded. The DocumentsService re-checks the buffer length so
        // unit-tests can exercise the cap without spinning multer up.
        // Resolved once at module load (resolveFileSizeCap).
        fileSize: EXTRACT_FILE_SIZE_CAP,
      },
    }),
  )
  async extract(
    @CurrentUser() userId: string,
    @UploadedFile() file: UploadFile | undefined,
    @Body('tool_id') toolId: string | undefined,
    @Body('options') options: string | undefined,
    @Req() req: Request,
  ): Promise<DocumentExtractResponse> {
    if (!toolId || typeof toolId !== 'string' || toolId.length === 0) {
      throw new BadRequestException(
        errorBody(400, 'document_tool_missing', 'tool_id is required.', 'tool_id'),
      );
    }
    if (!file) {
      throw new BadRequestException(
        errorBody(400, 'document_file_missing', 'No file received.', 'file'),
      );
    }
    try {
      return await this.service.extract(
        {
          userId,
          toolId,
          options,
          mimeType: file.mimetype,
          buffer: file.buffer,
        },
        requestIdFromHeaders(req),
      );
    } catch (err) {
      throw mapClientError(err);
    }
  }

  @Get('jobs/:id')
  async job(@Param('id') id: string, @Req() req: Request): Promise<DocumentJobStatus> {
    if (!UUID_V4.test(id)) {
      throw new BadRequestException(
        errorBody(400, 'document_job_id_invalid', 'jobId must be a UUIDv4.', 'id'),
      );
    }
    try {
      return await this.service.getJob(id, requestIdFromHeaders(req));
    } catch (err) {
      throw mapClientError(err);
    }
  }
}

function errorBody(
  statusCode: number,
  code: ApiErrorCode,
  message: string,
  field?: string,
): ApiErrorBody {
  return { statusCode, code, message, ...(field !== undefined ? { field } : {}) };
}

/**
 * Map client / validation errors to HTTP exceptions. Centralized so each
 * endpoint stays readable.
 */
function mapClientError(err: unknown): HttpException {
  if (err instanceof DocumentValidationError) {
    const body = errorBody(err.status, err.code, err.userMessage);
    if (err.status === 413) return new PayloadTooLargeException(body);
    if (err.status === 415) return new UnsupportedMediaTypeException(body);
    return new BadRequestException(body);
  }
  if (err instanceof DocumentsSidecarUnreachableError) {
    return new ServiceUnavailableException(
      errorBody(
        503,
        'document_service_unavailable',
        'The document service is temporarily unreachable.',
      ),
    );
  }
  if (err instanceof DocumentsSidecarHttpError) {
    // Pass through 4xx (e.g. 404 unknown jobId or tool_id, 422 invalid
    // options) with the service's reason; collapse 5xx to 502 so the web app
    // never sees a raw upstream code. A 401 or 403 means the service refused
    // the gateway's own token (#120), not the user: also 502, so the web app
    // does not show its sign-in texts.
    const refusedGateway = err.status === 401 || err.status === 403;
    if (err.status >= 400 && err.status < 500 && !refusedGateway) {
      return new HttpException(
        errorBody(
          err.status,
          'document_service_rejected',
          err.bodyText.length > 0 ? err.bodyText : `document service HTTP ${err.status}`,
        ),
        err.status,
      );
    }
    return new HttpException(
      errorBody(
        HttpStatus.BAD_GATEWAY,
        'document_service_error',
        'The document service failed unexpectedly.',
      ),
      HttpStatus.BAD_GATEWAY,
    );
  }
  if (err instanceof HttpException) return err;
  // Never echo an unexpected error to the client: its message can name paths,
  // hosts or internals. A summary goes to the log (errorSummary).
  logger.error(`document request failed unexpectedly: ${errorSummary(err)}`);
  return new InternalServerErrorException('The document request failed unexpectedly.');
}

/**
 * Resolve the multer file-size cap from config at module-load time. The
 * decorator runs before DI, so we re-read the config file here through the
 * same loader the ConfigModule uses. Falls back to 25 MB when absent.
 */
function resolveFileSizeCap(): number {
  try {
    // Lazy require to avoid a circular import (config -> module -> controller).
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    const { loadConfig } = require('../config/configuration');
    const cfg = loadConfig();
    const mb = cfg?.documentTools?.maxFileSizeMb;
    if (typeof mb === 'number' && mb > 0) return mb * 1024 * 1024;
  } catch {
    // Fall through to default — keep boot resilient if config is missing
    // during a unit-test that imports the controller class directly.
  }
  return 25 * 1024 * 1024;
}
