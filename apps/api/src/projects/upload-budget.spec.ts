/**
 * UploadMemoryBudget and UploadMemoryInterceptor (#386) without HTTP: admission within the
 * budget (one upload larger than the budget only on its own), the refusals (411, 413, 503) before
 * the handler runs, and exactly one release per reservation: on success, on an error, on a
 * response that closes first (a client abort), and when the handler throws at once.
 */

import { EventEmitter } from 'node:events';

import { type CallHandler, type ExecutionContext, HttpException, Logger } from '@nestjs/common';
import type { ApiErrorBody } from '@polder-ai/shared-types';
import { Subject, firstValueFrom, lastValueFrom, of, throwError } from 'rxjs';

import { DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB } from '../config/configuration';

import { UPLOAD_SIZE_CAP } from './projects.guards';
import {
  MULTIPART_FRAMING_ALLOWANCE,
  UploadMemoryBudget,
  UploadMemoryInterceptor,
} from './upload-budget';

const MIB = 1024 * 1024;

describe('UploadMemoryBudget', () => {
  it('takes projects.maxUploadMemoryMb, else the default', () => {
    expect(new UploadMemoryBudget({ maxUploadMemoryMb: 2 }).limitBytes).toBe(2 * MIB);
    expect(new UploadMemoryBudget({}).limitBytes).toBe(DEFAULT_PROJECT_MAX_UPLOAD_MEMORY_MB * MIB);
  });

  it('admits while the sum fits, one larger than the budget only alone, releases once', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const a = budget.tryReserve(MIB / 2);
    const b = budget.tryReserve(MIB / 2);
    expect(a).not.toBeNull();
    expect(b).not.toBeNull();
    expect(budget.tryReserve(1)).toBeNull();
    expect(budget.bytesInFlight).toBe(MIB);

    a?.();
    a?.();
    expect(budget.bytesInFlight).toBe(MIB / 2);
    expect(budget.uploadsInFlight).toBe(1);
    expect(budget.tryReserve(MIB)).toBeNull();
    b?.();

    const alone = budget.tryReserve(3 * MIB);
    expect(alone).not.toBeNull();
    // Above the budget on its own: nothing else fits until it is released.
    expect(budget.tryReserve(1)).toBeNull();
    alone?.();
    expect(budget.tryReserve(1)).not.toBeNull();
  });

  it('refuses a length that is no byte count', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    expect(budget.tryReserve(-1)).toBeNull();
    expect(budget.tryReserve(1.5)).toBeNull();
    expect(budget.tryReserve(Number.NaN)).toBeNull();
    expect(budget.uploadsInFlight).toBe(0);
  });
});

describe('UploadMemoryInterceptor', () => {
  beforeAll(() => {
    jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterAll(() => jest.restoreAllMocks());

  type FakeRequest = {
    headers: Record<string, string>;
    destroyed: boolean;
    [UPLOAD_SIZE_CAP]?: number;
  };

  function context(
    headers: Record<string, string>,
    cap = MIB,
  ): { ctx: ExecutionContext; req: FakeRequest; res: EventEmitter } {
    const req: FakeRequest = { headers, destroyed: false, [UPLOAD_SIZE_CAP]: cap };
    const res = new EventEmitter();
    const ctx = {
      switchToHttp: () => ({ getRequest: () => req, getResponse: () => res }),
    } as unknown as ExecutionContext;
    return { ctx, req, res };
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
    const held = budget.tryReserve(MIB);
    const next = handler();
    expect(
      codeOf(() => interceptor.intercept(context({ 'content-length': '10' }).ctx, next)),
    ).toEqual({ status: 503, code: 'upload_busy' });
    expect(next.handle).not.toHaveBeenCalled();
    held?.();
    expect(budget.uploadsInFlight).toBe(0);
  });

  it('releases when the handler succeeds, and once only when the response closes after', async () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const { ctx, res } = context({ 'content-length': '1000' });
    const out = new UploadMemoryInterceptor(budget).intercept(ctx, handler());
    expect(budget.bytesInFlight).toBe(1000);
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

  it('releases when the response closes before the handler ends (a client abort)', () => {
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

  it('releases at once for a request that is already gone, and when the handler throws', () => {
    const budget = new UploadMemoryBudget({ maxUploadMemoryMb: 1 });
    const gone = context({ 'content-length': '1000' });
    gone.req.destroyed = true;
    new UploadMemoryInterceptor(budget).intercept(gone.ctx, { handle: () => new Subject() });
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
});
