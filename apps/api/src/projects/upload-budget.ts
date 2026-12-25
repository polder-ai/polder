/**
 * The memory budget of uploads in flight (#386). Multer keeps every upload of the project,
 * chat-file (/api/uploads), incognito and document-tools (/api/documents/extract) routes in
 * memory (memory storage), up to the route's size cap each. Without a budget, many parallel large
 * uploads could exhaust the gateway's memory, so:
 *
 *   - UploadMemoryBudget: one per gateway process (ProjectsModule exports it), the bytes that
 *     admitted uploads may hold together: `projects.maxUploadMemoryMb`. An upload is admitted
 *     while the sum stays within it; an upload larger than the whole budget only while no other
 *     upload is in flight, so a small budget never blocks the largest allowed file forever.
 *     One user's uploads may hold at most half of the budget together, with the same exception
 *     for one upload on its own, so a single user cannot hold the whole budget with slow
 *     uploads. The share is keyed on what the client cannot shed (#457, uploadShareKey): the
 *     signed-in user's `sub`, and without sign-in the connection's peer address, never the
 *     anonymous `polder_uid` cookie, which a client can drop to get a fresh id.
 *   - UploadMemoryInterceptor: bound after the route's size-cap interceptor and before the
 *     FileInterceptor, so it runs before multer reads a byte of the body. It reserves the
 *     request's Content-Length (Node's parser never delivers more body than that), refuses
 *     a request without one (411 `invalid_request`), one whose Content-Length is above the size
 *     cap plus the multipart framing (413, so a client cannot claim a huge length to hold the
 *     budget), one whose connection is already gone (400 `invalid_request`), and one that does
 *     not fit (503 `upload_busy`). The project routes read the cap ProjectUploadLimitInterceptor
 *     put on the request; another route subclasses the interceptor and overrides `capBytes`,
 *     `framingBytes` and `tooLarge` (DocumentUploadMemoryInterceptor).
 *   - The body must arrive within `projects.uploadTimeoutMs` of the admission; otherwise the
 *     connection is closed and the reservation released, so a slow client cannot hold its share
 *     for long.
 *
 * The reservation is released exactly once: when the handler's observable ends (success, error,
 * multer's refusal), when the response closes before the whole body was received (a client
 * abort: multer then fails the request, so no handler holds the bytes), or at the body timeout,
 * whichever comes first. A client that goes away after its whole body arrived keeps the
 * reservation until the handler ends: the handler still holds the buffer (it may wait in the
 * per-user queue and then send it to the agent), and every step after the body is bounded by its
 * own timeout.
 *
 * The budget counts body bytes. Multer's buffer and the copy sent to the agent can briefly hold
 * more than that, so the budget is a bound on the number and size of uploads in flight rather
 * than an exact figure of the process's memory.
 */

import { isIPv4 } from 'node:net';

import {
  type CallHandler,
  ExecutionContext,
  type HttpException,
  Inject,
  Injectable,
  InternalServerErrorException,
  Logger,
  type NestInterceptor,
} from '@nestjs/common';
import type { Request, Response } from 'express';
import { type Observable, finalize } from 'rxjs';

import {
  DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB,
  DEFAULT_PROJECT_UPLOAD_TIMEOUT_MS,
  type ProjectsConfig,
} from '../config/configuration';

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

/** The bytes and uploads one holder (the whole gateway, or one user) has in flight. */
interface Held {
  bytes: number;
  uploads: number;
}

@Injectable()
export class UploadMemoryBudget {
  private readonly limit: number;

  private readonly userLimit: number;

  private readonly timeoutMs: number;

  private readonly total: Held = { bytes: 0, uploads: 0 };

  private readonly users = new Map<string, Held>();

  constructor(
    @Inject(PROJECTS_CONFIG) cfg: Pick<ProjectsConfig, 'maxUploadMemoryMb' | 'uploadTimeoutMs'>,
  ) {
    this.limit = Math.floor((cfg.maxUploadMemoryMb ?? DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB) * MIB);
    this.userLimit = Math.floor(this.limit / 2);
    this.timeoutMs = cfg.uploadTimeoutMs ?? DEFAULT_PROJECT_UPLOAD_TIMEOUT_MS;
  }

  /** The budget in bytes. */
  get limitBytes(): number {
    return this.limit;
  }

  /** The bytes one user's uploads may hold together: half of the budget. */
  get userLimitBytes(): number {
    return this.userLimit;
  }

  /** Milliseconds an admitted upload has to deliver its whole body. */
  get receiveTimeoutMs(): number {
    return this.timeoutMs;
  }

  /** The bytes that admitted uploads hold now. */
  get bytesInFlight(): number {
    return this.total.bytes;
  }

  /** The uploads admitted and not yet released. */
  get uploadsInFlight(): number {
    return this.total.uploads;
  }

  /** The bytes that the admitted uploads of `userId` (a share key, uploadShareKey) hold now. */
  userBytesInFlight(userId: string): number {
    return this.users.get(userId)?.bytes ?? 0;
  }

  /**
   * Reserves `bytes` for `userId` and returns its release, or null when they do not fit: in the
   * budget, or in the user's half of it. An upload larger than the budget (or the user's half)
   * fits only while nothing else (of that user) is in flight.
   */
  tryReserve(bytes: number, userId: string): UploadRelease | null {
    if (!Number.isSafeInteger(bytes) || bytes < 0) return null;
    const user = this.users.get(userId) ?? { bytes: 0, uploads: 0 };
    if (!fits(this.total, bytes, this.limit) || !fits(user, bytes, this.userLimit)) return null;
    this.total.bytes += bytes;
    this.total.uploads += 1;
    user.bytes += bytes;
    user.uploads += 1;
    this.users.set(userId, user);
    let released = false;
    return () => {
      if (released) return;
      released = true;
      this.total.bytes -= bytes;
      this.total.uploads -= 1;
      user.bytes -= bytes;
      user.uploads -= 1;
      if (user.uploads === 0) this.users.delete(userId);
    };
  }
}

/** True when `bytes` more fit next to what `held` holds, or `held` holds nothing. */
function fits(held: Held, bytes: number, limit: number): boolean {
  return held.uploads === 0 || held.bytes + bytes <= limit;
}

/**
 * The holder of a request's share of the budget (#457).
 *
 *   - Signed in (the AuthGuard put the verified session on the request): the session's `sub`.
 *   - Otherwise the user id is the anonymous `polder_uid` cookie (or `X-User-Id`), which the
 *     client chooses: without it the next request gets a fresh id. So the share is keyed on the
 *     connection's peer address instead. The socket's address, not `req.ip`: `trust proxy`
 *     takes X-Forwarded-For from loopback, and a client on loopback can set that header itself.
 *     Every loopback address is one holder, as a local client can pick any of 127.0.0.0/8 as its
 *     source. Behind a local reverse proxy all anonymous uploads therefore share one half.
 */
export function uploadShareKey(req: Request): string {
  const sub = (req as Request & { session?: { sub?: unknown } }).session?.sub;
  if (typeof sub === 'string' && sub.length > 0) return `user:${sub}`;
  return `address:${peerAddress(req.socket?.remoteAddress)}`;
}

/** The peer address as one holder: IPv4-mapped IPv6 unwrapped, every loopback address as one. */
function peerAddress(raw: string | undefined): string {
  if (typeof raw !== 'string' || raw.length === 0) return 'unknown';
  const lower = raw.toLowerCase();
  const addr = lower.startsWith('::ffff:') && isIPv4(lower.slice(7)) ? lower.slice(7) : lower;
  if (addr === '::1' || (isIPv4(addr) && addr.startsWith('127.'))) return 'loopback';
  return addr;
}

/** The request's Content-Length, or null when it is absent or not a plain decimal number. */
function contentLength(req: Request): number | null {
  const raw = req.headers['content-length'];
  if (typeof raw !== 'string' || !/^[0-9]{1,15}$/.test(raw)) return null;
  return Number(raw);
}

export const uploadLengthRequired = () =>
  projectError(411, 'invalid_request', 'An upload needs a Content-Length header.');

export const uploadInterrupted = () =>
  projectError(400, 'invalid_request', 'The upload was interrupted before it arrived.');

export const uploadBusy = () =>
  projectError(
    503,
    'upload_busy',
    'The server is receiving too many files at once. Try again in a moment.',
  );

@Injectable()
export class UploadMemoryInterceptor implements NestInterceptor {
  protected readonly logger = new Logger(UploadMemoryInterceptor.name);

  constructor(private readonly budget: UploadMemoryBudget) {}

  /** The route's size cap of the file, in bytes: the project routes' runtime setting. */
  protected capBytes(req: Request): number {
    return projectUploadLimits(req).fileSize;
  }

  /** The bytes a body may hold besides the file: the boundaries, part headers and fields. */
  protected framingBytes(): number {
    return MULTIPART_FRAMING_ALLOWANCE;
  }

  /** The route's 413 for a Content-Length above the cap plus the framing. */
  protected tooLarge(capBytes: number): HttpException {
    return projectFileTooLarge(Math.round((capBytes / MIB) * 100) / 100);
  }

  intercept(context: ExecutionContext, next: CallHandler): Observable<unknown> {
    const http = context.switchToHttp();
    const req = http.getRequest<Request & { userId?: string }>();
    const res = http.getResponse<Response>();
    const userId = req.userId;
    if (!userId) {
      throw new InternalServerErrorException(
        'UploadMemoryInterceptor used without IdentityMiddleware in the request pipeline',
      );
    }
    const length = contentLength(req);
    if (length === null) throw uploadLengthRequired();
    const cap = this.capBytes(req);
    if (length > cap + this.framingBytes()) throw this.tooLarge(cap);
    // A connection that went away before its body was in: multer would wait for a body that
    // never comes. (A body that some parser already read to its end is destroyed too, and fine.)
    if (req.destroyed && !req.readableEnded) throw uploadInterrupted();
    const share = uploadShareKey(req);
    const reserved = this.budget.tryReserve(length, share);
    if (reserved === null) {
      this.logger.warn({
        msg: 'upload refused: the memory budget of uploads in flight is used up',
        userId,
        bytes: length,
        bytesInFlight: this.budget.bytesInFlight,
        uploadsInFlight: this.budget.uploadsInFlight,
        limitBytes: this.budget.limitBytes,
        userBytesInFlight: this.budget.userBytesInFlight(share),
        userLimitBytes: this.budget.userLimitBytes,
      });
      throw uploadBusy();
    }
    const timeoutMs = this.budget.receiveTimeoutMs;
    let timer: NodeJS.Timeout | undefined;
    const release: UploadRelease = () => {
      clearTimeout(timer);
      reserved();
    };
    timer = setTimeout(() => {
      if (req.readableEnded) return;
      this.logger.warn({
        msg: 'upload cut off: the body did not arrive within projects.uploadTimeoutMs',
        userId,
        bytes: length,
        timeoutMs,
      });
      release();
      req.destroy();
    }, timeoutMs);
    timer.unref();
    req.once('end', () => clearTimeout(timer));
    // Before the whole body is in, a closed connection fails the request in multer, so nothing
    // holds the bytes. After it, the handler does until it ends (finalize).
    res.once('close', () => {
      if (!req.readableEnded) release();
    });
    try {
      return next.handle().pipe(finalize(release));
    } catch (err) {
      release();
      throw err;
    }
  }
}
