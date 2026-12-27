/**
 * The `Retry-After` header between the gateway and its busy upstreams (#300): fusion and the
 * filesystem agent answer 429 with whole seconds, and the gateway passes them on to its client.
 */

import type { Response as ExpressResponse } from 'express';

/** The whole seconds of an upstream's `Retry-After`, or undefined without a readable one. */
export function retryAfterSeconds(res: Response): number | undefined {
  const value = res.headers.get('retry-after')?.trim() ?? '';
  return /^\d{1,9}$/.test(value) ? Number(value) : undefined;
}

/** Sets `Retry-After` on the client's response; call it before throwing the 429. */
export function setRetryAfter(res: ExpressResponse | undefined, seconds: number | undefined): void {
  if (seconds !== undefined) res?.setHeader('Retry-After', String(seconds));
}
