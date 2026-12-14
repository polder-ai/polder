/**
 * The memory budget of uploads in flight (#386). Multer keeps every upload of the project,
 * chat-file (/api/uploads) and incognito routes in memory (memory storage), up to the runtime
 * setting `projects.maxFileSizeMb` (at most 100 MiB) each. Without a budget, many parallel large
 * uploads could exhaust the gateway's memory, so:
 *
 *   - UploadMemoryBudget: one per gateway process (ProjectsModule exports it), the bytes that
 *     admitted uploads may hold together: `projects.maxUploadMemoryMb`. An upload is admitted
 *     while the sum stays within it; an upload larger than the whole budget only while no other
 *     upload is in flight, so a small budget never blocks the largest allowed file forever.
 *   - UploadMemoryInterceptor: bound after the size-cap interceptor and before the
 *     FileInterceptor, so it runs before multer reads a byte of the body. It reserves the
 *     request's Content-Length (Node's parser never delivers more body than that), refuses
 *     a request without one (411 `invalid_request`), one whose Content-Length is above the size
 *     cap plus the multipart framing (413 `project_file_too_large`, so a client cannot claim a
 *     huge length to hold the budget), and one that does not fit (503 `upload_busy`). The
 *     reservation is released exactly once: when the handler's observable ends (success,
 *     error, multer's refusal) or when the response closes (also a client abort), whichever
 *     comes first.
 *
 * The budget counts body bytes. Multer's buffer and the copy sent to the agent can briefly hold
 * more than that, so the budget is a bound on the number and size of uploads in flight rather
 * than an exact figure of the process's memory.
 */

import {
  type CallHandler,
  ExecutionContext,
  Inject,
  Injectable,
  Logger,
  type NestInterceptor,
} from '@nestjs/common';
import type { Request, Response } from 'express';
import { type Observable, finalize } from 'rxjs';

import { DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB, type ProjectsConfig } from '../config/configuration';

import { projectError, projectFileTooLarge } from './projects.errors';
import { projectUploadLimits } from './projects.guards';
import { PROJECTS_CONFIG } from './projects.tokens';

const MIB = 1024 * 1024;

/**
 * The bytes of a multipart body besides the file: the boundary lines and the one part's headers
 * (busboy reads at most 16 KiB of them). A Content-Length above the size cap plus this is
 * refused before the body is read.
 */
export const MULTIPART_FRAMING_ALLOWANCE = 64 * 1024;

/** Releases one reservation; calling it again does nothing. */
export type UploadRelease = () => void;

@Injectable()
export class UploadMemoryBudget {
  private readonly limit: number;

  private bytes = 0;

  private uploads = 0;

  constructor(@Inject(PROJECTS_CONFIG) cfg: Pick<ProjectsConfig, 'maxUploadMemoryMb'>) {
    this.limit = Math.floor((cfg.maxUploadMemoryMb ?? DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB) * MIB);
  }

  /** The budget in bytes. */
  get limitBytes(): number {
    return this.limit;
  }

  /** The bytes that admitted uploads hold now. */
  get bytesInFlight(): number {
    return this.bytes;
  }

  /** The uploads admitted and not yet released. */
  get uploadsInFlight(): number {
    return this.uploads;
  }

  /**
   * Reserves `bytes` and returns its release, or null when they do not fit. An upload larger
   * than the whole budget fits only while nothing else is in flight.
   */
  tryReserve(bytes: number): UploadRelease | null {
    if (!Number.isSafeInteger(bytes) || bytes < 0) return null;
    if (this.uploads > 0 && this.bytes + bytes > this.limit) return null;
    this.bytes += bytes;
    this.uploads += 1;
    let released = false;
    return () => {
      if (released) return;
      released = true;
      this.bytes -= bytes;
      this.uploads -= 1;
    };
  }
}

/** The request's Content-Length, or null when it is absent or not a plain decimal number. */
function contentLength(req: Request): number | null {
  const raw = req.headers['content-length'];
  if (typeof raw !== 'string' || !/^[0-9]{1,15}$/.test(raw)) return null;
  return Number(raw);
}

export const uploadLengthRequired = () =>
  projectError(411, 'invalid_request', 'An upload needs a Content-Length header.');

export const uploadBusy = () =>
  projectError(
    503,
    'upload_busy',
    'The server is receiving too many files at once. Try again in a moment.',
  );

@Injectable()
export class UploadMemoryInterceptor implements NestInterceptor {
  private readonly logger = new Logger(UploadMemoryInterceptor.name);

  constructor(private readonly budget: UploadMemoryBudget) {}

  intercept(context: ExecutionContext, next: CallHandler): Observable<unknown> {
    const http = context.switchToHttp();
    const req = http.getRequest<Request>();
    const res = http.getResponse<Response>();
    const length = contentLength(req);
    if (length === null) throw uploadLengthRequired();
    const cap = projectUploadLimits(req).fileSize;
    if (length > cap + MULTIPART_FRAMING_ALLOWANCE) {
      throw projectFileTooLarge(Math.round((cap / MIB) * 100) / 100);
    }
    const release = this.budget.tryReserve(length);
    if (release === null) {
      this.logger.warn({
        msg: 'upload refused: the memory budget of uploads in flight is used up',
        bytes: length,
        bytesInFlight: this.budget.bytesInFlight,
        uploadsInFlight: this.budget.uploadsInFlight,
        limitBytes: this.budget.limitBytes,
      });
      throw uploadBusy();
    }
    res.once('close', release);
    if (req.destroyed) release();
    try {
      return next.handle().pipe(finalize(release));
    } catch (err) {
      release();
      throw err;
    }
  }
}
