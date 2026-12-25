/**
 * UploadMemoryBudget and UploadMemoryInterceptor (#386) without HTTP: admission within the
 * budget (one upload larger than the budget only on its own) and within one user's half of it,
 * the refusals (411, 413, 400 for a request already gone, 503) before the handler runs, the body
 * timeout, and exactly one release per reservation: on success, on an error, on a response that
 * closes before the body is in (a client abort mid-body), and when the handler throws at once. A
 * response that closes after the whole body arrived keeps the reservation until the handler ends.
 */

import { EventEmitter } from 'node:events';

import { type CallHandler, type ExecutionContext, HttpException, Logger } from '@nestjs/common';
import type { ApiErrorBody } from '@polder-ai/shared-types';
import { Subject, firstValueFrom, lastValueFrom, of, throwError } from 'rxjs';

import {
  DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB,
  DEFAULT_PROJECT_UPLOAD_TIMEOUT_MS,
} from '../config/configuration';

import { UPLOAD_SIZE_CAP } from './projects.guards';
import {
  MULTIPART_FRAMING_ALLOWANCE,
  UploadMemoryBudget,
  UploadMemoryInterceptor,
} from './upload-budget';

const MIB = 1024 * 1024;

describe('UploadMemoryBudget', () => {
  it('takes projects.maxUploadMemoryMb and projects.uploadTimeoutMs, else the defaults', () => {
    const set = new UploadMemoryBudget({ maxUploadMemoryMb: 2, uploadTimeoutMs: 5000 });
    expect(set.limitBytes).toBe(2 * MIB);
    expect(set.userLimitBytes).toBe(MIB);
    expect(set.receiveTimeoutMs).toBe(5000);
    const unset = new UploadMemoryBudget({});
    expect(unset.limitBytes).toBe(DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB * MIB);
    expect(unset.receiveTimeoutMs).toBe(DEFAULT_PROJECT_UPLOAD_TIMEOUT_MS);
  });

  it('admits while the sum fits, one larger than the budget only alone, releases once', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const a = budget.tryReserve(MIB / 2, 'user-a');
    const b = budget.tryReserve(MIB / 2, 'user-b');
    expect(a).not.toBeNull();
    expect(b).not.toBeNull();
    expect(budget.tryReserve(1, 'user-c')).toBeNull();
    expect(budget.bytesInFlight).toBe(MIB);

    a?.();
    a?.();
    expect(budget.bytesInFlight).toBe(MIB / 2);
    expect(budget.uploadsInFlight).toBe(1);
    expect(budget.tryReserve(MIB, 'user-c')).toBeNull();
    b?.();

    const alone = budget.tryReserve(3 * MIB, 'user-a');
    expect(alone).not.toBeNull();
    // Above the budget on its own: nothing else fits until it is released.
    expect(budget.tryReserve(1, 'user-b')).toBeNull();
    alone?.();
    expect(budget.tryReserve(1, 'user-b')).not.toBeNull();
  });

  it('one user holds at most half of the budget; one upload above that only alone', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 4 });
    const first = budget.tryReserve(MIB, 'user-a');
    const second = budget.tryReserve(MIB, 'user-a');
    expect(first).not.toBeNull();
    expect(second).not.toBeNull();
    // A third would take user-a above 2 MiB; the budget itself still has room.
    expect(budget.tryReserve(1, 'user-a')).toBeNull();
    expect(budget.userBytesInFlight('user-a')).toBe(2 * MIB);
    const other = budget.tryReserve(2 * MIB, 'user-b');
    expect(other).not.toBeNull();
    first?.();
    second?.();
    other?.();
    expect(budget.userBytesInFlight('user-a')).toBe(0);

    // One upload above the user's half is admitted while that user has nothing else in flight.
    const big = budget.tryReserve(3 * MIB, 'user-a');
    expect(big).not.toBeNull();
    expect(budget.tryReserve(1, 'user-a')).toBeNull();
    expect(budget.tryReserve(1, 'user-b')).not.toBeNull();
  });

  it('refuses a length that is no byte count', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    expect(budget.tryReserve(-1, 'user-a')).toBeNull();
    expect(budget.tryReserve(1.5, 'user-a')).toBeNull();
    expect(budget.tryReserve(Number.NaN, 'user-a')).toBeNull();
    expect(budget.uploadsInFlight).toBe(0);
  });
});
describe('UploadMemoryInterceptor', () => {
  let warn: jest.SpyInstance;
  beforeEach(() => {
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => jest.restoreAllMocks());

  type FakeRequest = EventEmitter & {
    headers: Record<string, string>;
    destroyed: boolean;
    readableEnded: boolean;
    userId?: string;
    session?: { sub: string };
    socket: { remoteAddress?: string };
    destroy: jest.Mock;
    [UPLOAD_SIZE_CAP]?: number;
  };

  function context(
    headers: Record<string, string>,
    cap = MIB,
    userId: string | null = 'user-a',
    peer: { sub?: string; address?: string } = {},
  ): { ctx: ExecutionContext; req: FakeRequest; res: EventEmitter } {
    const req = Object.assign(new EventEmitter(), {
      headers,
      destroyed: false,
      readableEnded: false,
      userId: userId ?? undefined,
      // What the AuthGuard puts on a signed-in request; IdentityMiddleware alone sets none.
      session: peer.sub === undefined ? undefined : { sub: peer.sub },
      socket: { remoteAddress: peer.address ?? '127.0.0.1' },
      destroy: jest.fn(),
      [UPLOAD_SIZE_CAP]: cap,
    }) as FakeRequest;
    const res = new EventEmitter();
    const ctx = {
      switchToHttp: () => ({ getRequest: () => req, getResponse: () => res }),
    } as unknown as ExecutionContext;
    return { ctx, req, res };
  }

  /** The whole body arrived: what Node's IncomingMessage does once multer read it. */
  function bodyReceived(req: FakeRequest): void {
    req.readableEnded = true;
    req.emit('end');
  }

  function codeOf(fn: () => unknown): { status: number; code: string } {
    try {
      fn();
    } catch (err) {
      expect(err).toBeInstanceOf(HttpException);
      const http = err as HttpException;
      return { status: http.getStatus(), code: (http.getResponse() as ApiErrorBody).code };
    }
    throw new Error('expected a refusal');
  }

  const handler = (): CallHandler & { handle: jest.Mock } => ({
    handle: jest.fn(() => of('done')),
  });

  it('411 without a usable Content-Length; the handler never runs', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const interceptor = new UploadMemoryInterceptor(budget);
    const cases: Record<string, string>[] = [
      {},
      { 'content-length': '' },
      { 'content-length': '12abc' },
    ];
    for (const headers of cases) {
      const next = handler();
      expect(codeOf(() => interceptor.intercept(context(headers).ctx, next))).toEqual({
        status: 411,
        code: 'invalid_request',
      });
      expect(next.handle).not.toHaveBeenCalled();
    }
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('a 500 without the user id of IdentityMiddleware', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const next = handler();
    const { ctx } = context({ 'content-length': '10' }, MIB, null);
    expect(codeOf(() => new UploadMemoryInterceptor(budget).intercept(ctx, next)).status).toBe(500);
    expect(next.handle).not.toHaveBeenCalled();
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('413 for a Content-Length above the size cap plus the multipart framing', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1000 });
    const interceptor = new UploadMemoryInterceptor(budget);
    const next = handler();
    const over = String(MIB + MULTIPART_FRAMING_ALLOWANCE + 1);
    expect(
      codeOf(() => interceptor.intercept(context({ 'content-length': over }).ctx, next)),
    ).toEqual({ status: 413, code: 'project_file_too_large' });
    expect(next.handle).not.toHaveBeenCalled();
    expect(budget.uploadsInFlight).toBe(0);
    const atLimit = String(MIB + MULTIPART_FRAMING_ALLOWANCE);
    interceptor.intercept(context({ 'content-length': atLimit }).ctx, next);
    expect(next.handle).toHaveBeenCalled();
  });

  it('503 upload_busy when it does not fit next to the uploads in flight', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const interceptor = new UploadMemoryInterceptor(budget);
    const held = budget.tryReserve(MIB, 'user-b');
    const next = handler();
    expect(
      codeOf(() => interceptor.intercept(context({ 'content-length': '10' }).ctx, next)),
    ).toEqual({ status: 503, code: 'upload_busy' });
    expect(next.handle).not.toHaveBeenCalled();
    held?.();
    expect(budget.uploadsInFlight).toBe(0);
  });

  it("503 upload_busy when it does not fit in the user's half, while another user fits", () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const interceptor = new UploadMemoryInterceptor(budget);
    const held = budget.tryReserve(MIB / 2, 'user:user-a');
    const next = handler();
    const mine = context({ 'content-length': '10' }, MIB, 'user-a', { sub: 'user-a' });
    expect(codeOf(() => interceptor.intercept(mine.ctx, next))).toEqual({
      status: 503,
      code: 'upload_busy',
    });
    expect(next.handle).not.toHaveBeenCalled();
    expect(warn).toHaveBeenCalledWith(
      expect.objectContaining({ userId: 'user-a', userBytesInFlight: MIB / 2 }),
    );
    const other = context({ 'content-length': '10' }, MIB, 'user-b', { sub: 'user-b' });
    interceptor.intercept(other.ctx, next);
    expect(next.handle).toHaveBeenCalledTimes(1);
    held?.();
  });

  describe("the user's share is keyed on what the client cannot shed (#457)", () => {
    /** Half of a 1 MiB budget, as the share's Content-Length. */
    const HALF = String(MIB / 2);

    it('without sign-in, a fresh polder_uid (a dropped cookie) still counts in the same share', () => {
      const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
      const interceptor = new UploadMemoryInterceptor(budget);
      const next = handler();
      const first = context({ 'content-length': HALF }, MIB, 'uid-first');
      interceptor.intercept(first.ctx, next);
      expect(next.handle).toHaveBeenCalledTimes(1);
      // IdentityMiddleware minted a new anonymous id for the request without the cookie.
      const fresh = context({ 'content-length': '10' }, MIB, 'uid-minted-fresh');
      expect(codeOf(() => interceptor.intercept(fresh.ctx, next))).toEqual({
        status: 503,
        code: 'upload_busy',
      });
      expect(next.handle).toHaveBeenCalledTimes(1);
      first.res.emit('close');
      expect(budget.uploadsInFlight).toBe(0);
    });

    it('every loopback source address, IPv4-mapped or not, is one share', () => {
      for (const address of ['127.0.0.2', '::ffff:127.0.0.1', '::1', '127.255.255.254']) {
        const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
        const interceptor = new UploadMemoryInterceptor(budget);
        const held = budget.tryReserve(MIB / 2, 'address:loopback');
        const next = handler();
        const req = context({ 'content-length': '10' }, MIB, 'uid-other', { address });
        expect(codeOf(() => interceptor.intercept(req.ctx, next)).code).toBe('upload_busy');
        held?.();
      }
    });

    it('without sign-in, two peer addresses are two shares', () => {
      const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
      const interceptor = new UploadMemoryInterceptor(budget);
      const next = handler();
      const a = context({ 'content-length': HALF }, MIB, 'uid-a', { address: '192.0.2.10' });
      const b = context({ 'content-length': HALF }, MIB, 'uid-b', {
        address: '::ffff:198.51.100.7',
      });
      for (const { ctx } of [a, b]) interceptor.intercept(ctx, next);
      expect(next.handle).toHaveBeenCalledTimes(2);
      expect(budget.userBytesInFlight('address:192.0.2.10')).toBe(MIB / 2);
      expect(budget.userBytesInFlight('address:198.51.100.7')).toBe(MIB / 2);
      for (const { res } of [a, b]) res.emit('close');
      expect(budget.uploadsInFlight).toBe(0);
    });

    it('signed in, the share is the session sub: one address, two users, two shares', () => {
      const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
      const interceptor = new UploadMemoryInterceptor(budget);
      const next = handler();
      const a = context({ 'content-length': HALF }, MIB, 'sub-a', { sub: 'sub-a' });
      const b = context({ 'content-length': HALF }, MIB, 'sub-b', { sub: 'sub-b' });
      for (const { ctx } of [a, b]) interceptor.intercept(ctx, next);
      expect(next.handle).toHaveBeenCalledTimes(2);
      expect(budget.userBytesInFlight('user:sub-a')).toBe(MIB / 2);
      expect(budget.userBytesInFlight('address:loopback')).toBe(0);
      for (const { res } of [a, b]) res.emit('close');
      expect(budget.uploadsInFlight).toBe(0);
    });

    it('one anonymous user keeps the whole half: two uploads within it both fit', () => {
      const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
      const interceptor = new UploadMemoryInterceptor(budget);
      const next = handler();
      const quarter = String(MIB / 4);
      const uploads = [
        context({ 'content-length': quarter }),
        context({ 'content-length': quarter }),
      ];
      for (const { ctx } of uploads) interceptor.intercept(ctx, next);
      expect(next.handle).toHaveBeenCalledTimes(2);
      expect(budget.userBytesInFlight('address:loopback')).toBe(MIB / 2);
      for (const { res } of uploads) res.emit('close');
      expect(budget.uploadsInFlight).toBe(0);
    });
  });

  it('releases when the handler succeeds, and once only when the response closes after', async () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const { ctx, req, res } = context({ 'content-length': '1000' });
    const out = new UploadMemoryInterceptor(budget).intercept(ctx, handler());
    expect(budget.bytesInFlight).toBe(1000);
    bodyReceived(req);
    expect(await lastValueFrom(out)).toBe('done');
    expect(budget.bytesInFlight).toBe(0);
    res.emit('close');
    expect(budget.bytesInFlight).toBe(0);
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('releases when the handler fails (multer, the service, the agent)', async () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const { ctx } = context({ 'content-length': '1000' });
    const out = new UploadMemoryInterceptor(budget).intercept(ctx, {
      handle: () => throwError(() => new Error('synthetic failure')),
    });
    await expect(firstValueFrom(out)).rejects.toThrow('synthetic failure');
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('releases when the response closes before the whole body is in (an abort mid-body)', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const pending = new Subject<unknown>();
    const { ctx, res } = context({ 'content-length': '1000' });
    const sub = new UploadMemoryInterceptor(budget)
      .intercept(ctx, { handle: () => pending })
      .subscribe({ error: () => undefined });
    expect(budget.uploadsInFlight).toBe(1);
    res.emit('close');
    expect(budget.uploadsInFlight).toBe(0);
    pending.error(new Error('aborted'));
    sub.unsubscribe();
    expect(budget.bytesInFlight).toBe(0);
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('keeps the reservation of a client gone after its whole body until the handler ends', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const pending = new Subject<unknown>();
    const { ctx, req, res } = context({ 'content-length': '1000' });
    const sub = new UploadMemoryInterceptor(budget)
      .intercept(ctx, { handle: () => pending })
      .subscribe({ error: () => undefined });
    bodyReceived(req);
    res.emit('close');
    // The handler still holds the buffer (the per-user queue, then the agent).
    expect(budget.bytesInFlight).toBe(1000);
    expect(budget.uploadsInFlight).toBe(1);
    pending.next('stored');
    pending.complete();
    sub.unsubscribe();
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('refuses a request that is already gone before reserving; releases when the handler throws', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const gone = context({ 'content-length': '1000' });
    gone.req.destroyed = true;
    const next = handler();
    expect(codeOf(() => new UploadMemoryInterceptor(budget).intercept(gone.ctx, next))).toEqual({
      status: 400,
      code: 'invalid_request',
    });
    expect(next.handle).not.toHaveBeenCalled();
    expect(budget.uploadsInFlight).toBe(0);

    const { ctx } = context({ 'content-length': '1000' });
    expect(() =>
      new UploadMemoryInterceptor(budget).intercept(ctx, {
        handle: () => {
          throw new Error('synthetic');
        },
      }),
    ).toThrow('synthetic');
    expect(budget.uploadsInFlight).toBe(0);
  });

  describe('the body timeout (projects.uploadTimeoutMs)', () => {
    beforeEach(() => jest.useFakeTimers());
    afterEach(() => jest.useRealTimers());

    it('cuts off a body that is not in by then and releases its reservation', () => {
      const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1, uploadTimeoutMs: 1000 });
      const { ctx, req } = context({ 'content-length': '1000' });
      const sub = new UploadMemoryInterceptor(budget)
        .intercept(ctx, { handle: () => new Subject() })
        .subscribe();
      jest.advanceTimersByTime(999);
      expect(req.destroy).not.toHaveBeenCalled();
      expect(budget.uploadsInFlight).toBe(1);
      jest.advanceTimersByTime(1);
      expect(req.destroy).toHaveBeenCalledTimes(1);
      expect(budget.uploadsInFlight).toBe(0);
      expect(warn).toHaveBeenCalledWith(
        expect.objectContaining({ userId: 'user-a', bytes: 1000, timeoutMs: 1000 }),
      );
      sub.unsubscribe();
    });

    it('leaves a body that arrived in time alone, and the handler keeps the reservation', () => {
      const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1, uploadTimeoutMs: 1000 });
      const pending = new Subject<unknown>();
      const { ctx, req } = context({ 'content-length': '1000' });
      const sub = new UploadMemoryInterceptor(budget)
        .intercept(ctx, { handle: () => pending })
        .subscribe();
      jest.advanceTimersByTime(500);
      bodyReceived(req);
      jest.advanceTimersByTime(5000);
      expect(req.destroy).not.toHaveBeenCalled();
      expect(budget.uploadsInFlight).toBe(1);
      pending.complete();
      sub.unsubscribe();
      expect(budget.uploadsInFlight).toBe(0);
      expect(jest.getTimerCount()).toBe(0);
    });
  });
});
