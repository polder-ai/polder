/**
 * Unit tests for MediaController — exercises the controller directly (not
 * via supertest) with a mocked MediaService, covering the error-mapping
 * chain:
 *   - happy path → 200 with image bytes + headers
 *   - bad source/mediaId → 400
 *   - unknown media → 404
 *   - agent unreachable / rejected upstream content → 502
 *   - If-None-Match revalidation → 304 without an upstream call, but only
 *     after the access check (403 beats 304)
 */

import { BadGatewayException, BadRequestException, NotFoundException } from '@nestjs/common';
import { Logger } from '@nestjs/common';
import type { Request, Response } from 'express';

import { AccessDeniedException } from '../access/access.errors';
import {
  ACTOR,
  REQUIRED_GROUP,
  accessHarness,
  customRole,
  requestAs,
  testSettings,
} from '../access/access.test-utils';
import type { AccessHarness } from '../access/access.test-utils';
import type { AccessPolicyService } from '../access/access-policy.service';

import { MediaController } from './media.controller';
import {
  MediaNotFoundError,
  MediaService,
  MediaUpstreamRejectedError,
  MediaUpstreamUnreachableError,
  MediaValidationError,
} from './media.service';

const VALID_MEDIA_ID = 'a'.repeat(64);
const PNG_BYTES = Buffer.from([0x89, 0x50, 0x4e, 0x47]);

function fakeReq(headers: Record<string, string> = {}): Request {
  return {
    headers,
    header: () => undefined,
    session: { sub: 'u', authorized: true, groups: [], iat: 0, exp: 0 },
  } as unknown as Request;
}

function withIfNoneMatch(req: Request, value: string): Request {
  return { ...req, headers: { ...req.headers, 'if-none-match': value } } as Request;
}

function fakeRes(): jest.Mocked<Response> {
  const res: Partial<jest.Mocked<Response>> = {
    setHeader: jest.fn().mockReturnThis(),
    status: jest.fn().mockReturnThis(),
    send: jest.fn().mockReturnThis(),
    end: jest.fn().mockReturnThis(),
  };
  return res as jest.Mocked<Response>;
}

describe('MediaController', () => {
  let legacy: AccessHarness;

  beforeAll(async () => {
    legacy = await accessHarness(testSettings({ access: { enabled: false } }));
  });
  afterAll(async () => {
    if (legacy.ds.isInitialized) await legacy.ds.destroy();
  });

  function build(
    serviceOverride: Partial<MediaService> = {},
    policy: AccessPolicyService = legacy.policy,
  ): {
    controller: MediaController;
    service: jest.Mocked<MediaService>;
  } {
    const service = {
      getMedia: jest.fn(),
      validate: jest.fn(),
      ...serviceOverride,
    } as unknown as jest.Mocked<MediaService>;
    const controller = new MediaController(service, policy);
    return { controller, service };
  }

  describe('roles and permissions', () => {
    const FINANCE = 'Team_Finance';
    let on: AccessHarness;

    beforeAll(async () => {
      jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
      jest.spyOn(Logger.prototype, 'log').mockImplementation(() => undefined);
      on = await accessHarness(testSettings());
      await on.policy.createRole(customRole({ groupName: FINANCE }), ACTOR);
    });
    afterAll(async () => {
      jest.restoreAllMocks();
      if (on.ds.isInitialized) await on.ds.destroy();
    });

    const ok = { buffer: PNG_BYTES, contentType: 'image/png', etag: VALID_MEDIA_ID };

    it('flag on: a source the role does not grant is 403 source_not_granted, before MediaService', async () => {
      const { controller, service } = build({}, on.policy);
      const res = fakeRes();
      const err = await controller
        .get('confluence', VALID_MEDIA_ID, undefined, requestAs([FINANCE]), res)
        .catch((e: unknown) => e);

      expect(err).toBeInstanceOf(AccessDeniedException);
      expect((err as AccessDeniedException).getResponse()).toEqual({
        statusCode: 403,
        code: 'source_not_granted',
        message: 'Your role does not grant access to the source Confluence.',
        source: 'confluence',
      });
      expect(service.getMedia).not.toHaveBeenCalled();
      expect(res.setHeader).not.toHaveBeenCalled();
    });

    it('flag on: a granted source is served', async () => {
      const { controller, service } = build({}, on.policy);
      service.getMedia.mockResolvedValueOnce(ok);
      const res = fakeRes();
      await controller.get(
        'confluence',
        VALID_MEDIA_ID,
        undefined,
        requestAs([REQUIRED_GROUP]),
        res,
      );
      expect(res.status).toHaveBeenCalledWith(200);
    });

    it('flag on: 403 beats 304 — a matching If-None-Match does not bypass a revoked source', async () => {
      const { controller, service } = build({}, on.policy);
      const res = fakeRes();
      const req = withIfNoneMatch(requestAs([FINANCE]), VALID_MEDIA_ID);
      const err = await controller
        .get('confluence', VALID_MEDIA_ID, undefined, req, res)
        .catch((e: unknown) => e);

      expect((err as AccessDeniedException).code).toBe('source_not_granted');
      expect(res.status).not.toHaveBeenCalled();
      expect(res.end).not.toHaveBeenCalled();
      expect(service.validate).not.toHaveBeenCalled();
      expect(service.getMedia).not.toHaveBeenCalled();
    });

    it('flag on: a granted source with a matching If-None-Match is 304', async () => {
      const { controller, service } = build({}, on.policy);
      const res = fakeRes();
      const req = withIfNoneMatch(requestAs([REQUIRED_GROUP]), `"${VALID_MEDIA_ID}"`);
      await controller.get('confluence', VALID_MEDIA_ID, undefined, req, res);
      expect(res.status).toHaveBeenCalledWith(304);
      expect(service.getMedia).not.toHaveBeenCalled();
    });

    it('flag on: a user without access is 403 no_access_role', async () => {
      const { controller, service } = build({}, on.policy);
      const err = await controller
        .get('confluence', VALID_MEDIA_ID, undefined, requestAs(['Other']), fakeRes())
        .catch((e: unknown) => e);
      expect((err as AccessDeniedException).code).toBe('no_access_role');
      expect(service.getMedia).not.toHaveBeenCalled();
    });

    it('flag on: an unknown source name stays MediaService’s 400, not a policy 403', async () => {
      const { controller, service } = build({}, on.policy);
      service.getMedia.mockRejectedValueOnce(new MediaValidationError('Unknown media source'));
      await expect(
        controller.get('sharepoint', VALID_MEDIA_ID, undefined, requestAs([FINANCE]), fakeRes()),
      ).rejects.toBeInstanceOf(BadRequestException);
    });

    it.each(['sharepoint', 'wiki'])(
      'flag on: a user without access gets 403 no_access_role for the unknown source %s too',
      async (source) => {
        // Unknown and disabled ids answer like an enabled one: nothing to tell them apart by.
        const { controller, service } = build({}, on.policy);
        const err = await controller
          .get(source, VALID_MEDIA_ID, undefined, requestAs(['Other']), fakeRes())
          .catch((e: unknown) => e);
        expect(err).toBeInstanceOf(AccessDeniedException);
        expect((err as AccessDeniedException).code).toBe('no_access_role');
        expect(service.validate).not.toHaveBeenCalled();
        expect(service.getMedia).not.toHaveBeenCalled();
      },
    );

    it('flag off: every configured source is allowed for any group', async () => {
      const { controller, service } = build();
      service.getMedia.mockResolvedValueOnce(ok);
      const res = fakeRes();
      await controller.get('confluence', VALID_MEDIA_ID, undefined, requestAs([FINANCE]), res);
      expect(res.status).toHaveBeenCalledWith(200);
    });
  });

  it('happy path: sets headers and sends the image bytes', async () => {
    const { controller, service } = build();
    service.getMedia.mockResolvedValueOnce({
      buffer: PNG_BYTES,
      contentType: 'image/png',
      etag: VALID_MEDIA_ID,
    });
    const res = fakeRes();

    await controller.get('confluence', VALID_MEDIA_ID, undefined, fakeReq(), res);

    expect(service.getMedia).toHaveBeenCalledWith('confluence', VALID_MEDIA_ID, '', undefined);
    expect(res.setHeader).toHaveBeenCalledWith('Content-Type', 'image/png');
    expect(res.setHeader).toHaveBeenCalledWith('X-Content-Type-Options', 'nosniff');
    expect(res.setHeader).toHaveBeenCalledWith('Cache-Control', 'private, no-cache');
    expect(res.setHeader).toHaveBeenCalledWith('ETag', VALID_MEDIA_ID);
    expect(res.status).toHaveBeenCalledWith(200);
    expect(res.send).toHaveBeenCalledWith(PNG_BYTES);
  });

  it('returns 400 when the service rejects the source/mediaId', async () => {
    const { controller, service } = build();
    service.getMedia.mockRejectedValueOnce(new MediaValidationError('bad input'));
    await expect(
      controller.get('not-a-source', VALID_MEDIA_ID, undefined, fakeReq(), fakeRes()),
    ).rejects.toBeInstanceOf(BadRequestException);
  });

  it('returns 404 when the media is unknown at the agent', async () => {
    const { controller, service } = build();
    service.getMedia.mockRejectedValueOnce(new MediaNotFoundError());
    await expect(
      controller.get('confluence', VALID_MEDIA_ID, undefined, fakeReq(), fakeRes()),
    ).rejects.toBeInstanceOf(NotFoundException);
  });

  it('returns 502 when the agent is unreachable', async () => {
    const { controller, service } = build();
    service.getMedia.mockRejectedValueOnce(new MediaUpstreamUnreachableError());
    try {
      await controller.get('confluence', VALID_MEDIA_ID, undefined, fakeReq(), fakeRes());
      fail('expected BadGatewayException');
    } catch (err) {
      expect(err).toBeInstanceOf(BadGatewayException);
      const response = (err as BadGatewayException).getResponse();
      const message =
        typeof response === 'string' ? response : (response as { message?: string }).message;
      expect(message).toMatch(/temporarily unreachable/i);
    }
  });

  it('returns 502 when the upstream content is rejected (non-image / magic-bytes mismatch)', async () => {
    const { controller, service } = build();
    service.getMedia.mockRejectedValueOnce(
      new MediaUpstreamRejectedError('The media content does not match its Content-Type.'),
    );
    await expect(
      controller.get('confluence', VALID_MEDIA_ID, undefined, fakeReq(), fakeRes()),
    ).rejects.toBeInstanceOf(BadGatewayException);
  });

  it('forwards a allow-listed ?w= and labels the response with the agent ETag', async () => {
    const { controller, service } = build();
    service.getMedia.mockResolvedValueOnce({
      buffer: PNG_BYTES,
      contentType: 'image/webp',
      etag: `${VALID_MEDIA_ID}-w256`,
    });
    const res = fakeRes();

    await controller.get('confluence', VALID_MEDIA_ID, '256', fakeReq(), res);

    expect(service.getMedia).toHaveBeenCalledWith('confluence', VALID_MEDIA_ID, '', 256);
    expect(res.setHeader).toHaveBeenCalledWith('Content-Type', 'image/webp');
    // The thumbnail shares its media id with the original, so reusing the id
    // as ETag would let a cache answer a full-size request with the 256 px
    // render. The agent's own ETag is the only thing that tells them apart.
    expect(res.setHeader).toHaveBeenCalledWith('ETag', `${VALID_MEDIA_ID}-w256`);
  });

  it('drops an unusable ?w= instead of failing the request', async () => {
    const { controller, service } = build();
    service.getMedia.mockResolvedValueOnce({
      buffer: PNG_BYTES,
      contentType: 'image/png',
      etag: VALID_MEDIA_ID,
    });

    await controller.get('confluence', VALID_MEDIA_ID, 'not-a-width', fakeReq(), fakeRes());

    expect(service.getMedia).toHaveBeenCalledWith('confluence', VALID_MEDIA_ID, '', undefined);
  });

  describe('revalidation (If-None-Match)', () => {
    const THUMB_ETAG = `${VALID_MEDIA_ID}-w256`;

    it.each([
      ['a bare tag', VALID_MEDIA_ID],
      ['a quoted tag', `"${VALID_MEDIA_ID}"`],
      ['a weak tag', `W/"${VALID_MEDIA_ID}"`],
      ['a list', `"${'b'.repeat(64)}", W/"${VALID_MEDIA_ID}"`],
    ])('answers 304 without body or upstream call for %s', async (_label, header) => {
      const { controller, service } = build();
      const res = fakeRes();

      await controller.get(
        'confluence',
        VALID_MEDIA_ID,
        undefined,
        fakeReq({ 'if-none-match': header }),
        res,
      );

      expect(service.validate).toHaveBeenCalledWith('confluence', VALID_MEDIA_ID);
      expect(service.getMedia).not.toHaveBeenCalled();
      expect(res.status).toHaveBeenCalledWith(304);
      expect(res.end).toHaveBeenCalledWith();
      expect(res.send).not.toHaveBeenCalled();
      expect(res.setHeader).toHaveBeenCalledWith('Cache-Control', 'private, no-cache');
      expect(res.setHeader).toHaveBeenCalledWith('ETag', VALID_MEDIA_ID);
      expect(res.setHeader).toHaveBeenCalledWith('X-Content-Type-Options', 'nosniff');
    });

    it('answers 200 from the agent when If-None-Match does not match', async () => {
      const { controller, service } = build();
      service.getMedia.mockResolvedValueOnce({
        buffer: PNG_BYTES,
        contentType: 'image/png',
        etag: VALID_MEDIA_ID,
      });
      const res = fakeRes();

      await controller.get(
        'confluence',
        VALID_MEDIA_ID,
        undefined,
        fakeReq({ 'if-none-match': `"${'b'.repeat(64)}", *` }),
        res,
      );

      expect(service.getMedia).toHaveBeenCalledTimes(1);
      expect(res.status).toHaveBeenCalledWith(200);
      expect(res.send).toHaveBeenCalledWith(PNG_BYTES);
    });

    it('never lets a thumbnail tag revalidate the full-size image', async () => {
      const { controller, service } = build();
      service.getMedia.mockResolvedValueOnce({
        buffer: PNG_BYTES,
        contentType: 'image/png',
        etag: VALID_MEDIA_ID,
      });
      const res = fakeRes();

      await controller.get(
        'confluence',
        VALID_MEDIA_ID,
        undefined,
        fakeReq({ 'if-none-match': THUMB_ETAG }),
        res,
      );

      expect(service.getMedia).toHaveBeenCalledTimes(1);
      expect(res.status).toHaveBeenCalledWith(200);
    });

    it('revalidates a ?w= request against the thumbnail tag or the original', async () => {
      for (const tag of [THUMB_ETAG, VALID_MEDIA_ID]) {
        const { controller, service } = build();
        const res = fakeRes();
        await controller.get(
          'confluence',
          VALID_MEDIA_ID,
          '256',
          fakeReq({ 'if-none-match': `"${tag}"` }),
          res,
        );
        expect(service.getMedia).not.toHaveBeenCalled();
        expect(res.status).toHaveBeenCalledWith(304);
        expect(res.setHeader).toHaveBeenCalledWith('ETag', tag);
      }
    });

    it('keeps the 400 for a bad id, whatever If-None-Match says', async () => {
      const { controller, service } = build({
        validate: jest.fn(() => {
          throw new MediaValidationError('bad id');
        }),
      });
      const res = fakeRes();

      await expect(
        controller.get('confluence', 'nope', undefined, fakeReq({ 'if-none-match': 'nope' }), res),
      ).rejects.toBeInstanceOf(BadRequestException);
      expect(res.status).not.toHaveBeenCalled();
      expect(service.getMedia).not.toHaveBeenCalled();
    });
  });
});
