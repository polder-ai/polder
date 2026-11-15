/**
 * Test helper: a claim code as tools/admin-url.py makes it. Imported only from *.spec.ts files.
 */

import { randomBytes } from 'node:crypto';

import { CLAIM_VERSION, claimMac } from './admin-session.service';

export function makeClaimCode(token: string, now: number = Date.now(), nonce?: string): string {
  const iat = String(Math.floor(now / 1000));
  const n = nonce ?? randomBytes(16).toString('base64url');
  return `${CLAIM_VERSION}.${iat}.${n}.${claimMac(token, iat, n)}`;
}
