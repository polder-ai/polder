/**
 * JsonBodyGuard: admin writes take JSON only (415 otherwise).
 *
 * A POST, PUT, PATCH or DELETE that carries a body must send `Content-Type: application/json`
 * (parameters such as `charset` allowed). Browsers send a cross-site form or a "simple" fetch
 * as `text/plain`, `application/x-www-form-urlencoded` or `multipart/form-data` without a CORS
 * preflight; refusing those is one more wall behind SameSite cookies and the Origin check of
 * TrustedRequestGuard. Requests without a body (a DELETE, POST /admin/logout) pass.
 */

import {
  CanActivate,
  ExecutionContext,
  Injectable,
  UnsupportedMediaTypeException,
} from '@nestjs/common';
import type { Request } from 'express';

const WRITE_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

/** True when the request announces a body (a non-zero length, or a chunked transfer). */
function hasBody(req: Request): boolean {
  const length = req.headers['content-length'];
  if (length !== undefined) return Number(length) > 0;
  return req.headers['transfer-encoding'] !== undefined;
}

/** True for `application/json`, with or without parameters, in any case. */
export function isJsonContentType(value: string | undefined): boolean {
  return (value ?? '').split(';', 1)[0]?.trim().toLowerCase() === 'application/json';
}

@Injectable()
export class JsonBodyGuard implements CanActivate {
  canActivate(context: ExecutionContext): boolean {
    const req = context.switchToHttp().getRequest<Request>();
    if (!WRITE_METHODS.has(req.method) || !hasBody(req)) return true;
    if (isJsonContentType(req.headers['content-type'])) return true;
    throw new UnsupportedMediaTypeException({
      statusCode: 415,
      error: 'Unsupported Media Type',
      message: 'Send the body as JSON (Content-Type: application/json)',
    });
  }
}
