/**
 * Unit tests for MediaService — covers the validation gates (source
 * allow-list, mediaId shape), upstream error mapping (404 → not-found,
 * network error → unreachable, other non-2xx → rejected) and the
 * Content-Type / magic-bytes cross-check on the fetched bytes.
 */

import type { MediaConfig, PolderConfig } from '../config/configuration';

import { MediaClient, MediaUpstreamHttpError, MediaUpstreamUnreachableError } from './media.client';
import {
  MediaNotFoundError,
  MediaService,
  MediaUpstreamRejectedError,
  MediaValidationError,
  parseVariantWidth,
  revalidatedEtag,
} from './media.service';

const VALID_MEDIA_ID = 'a'.repeat(64);
const PNG_BYTES = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00]);

function buildCfg(overrides: Partial<MediaConfig> = {}): MediaConfig {
  return {
    allowedSources: ['confluence', 'jira', 'filesystem'],
    timeoutMs: 1000,
    ...overrides,
  };
}

function buildAgents(): PolderConfig['agents'] {
  const agent = (id: 'confluence' | 'jira' | 'filesystem', port: number) => ({
    id,
    displayName: id,
    contract: '1.0',
    capabilities: ['search', 'media'] as const,
    authTokenEnv: null,
    endpoint: `http://127.0.0.1:${port}`,
    timeoutMs: 90000,
    topK: 5,
  });
  return {
    confluence: agent('confluence', 8888),
    jira: agent('jira', 9999),
    filesystem: agent('filesystem', 7777),
  };
}

describe('MediaService', () => {
  function build(
    clientOverride: Partial<MediaClient> = {},
    cfgOverride: Partial<MediaConfig> = {},
  ): {
    service: MediaService;
    client: jest.Mocked<MediaClient>;
  } {
    const client = {
      fetchMedia: jest.fn(),
      ...clientOverride,
    } as unknown as jest.Mocked<MediaClient>;
    const service = new MediaService(buildCfg(cfgOverride), buildAgents(), client);
    return { service, client };
  }

  describe('validate', () => {
    it('accepts a allow-listed source with a valid mediaId', () => {
      const { service } = build();
      expect(() => service.validate('confluence', VALID_MEDIA_ID)).not.toThrow();
    });

    it('rejects a source not on the allow-list with MediaValidationError', () => {
      // filesystem is a configured agent but not in this media allow-list.
      const { service } = build({}, { allowedSources: ['confluence', 'jira'] });
      expect(() => service.validate('filesystem', VALID_MEDIA_ID)).toThrow(MediaValidationError);
    });

    it('rejects an unknown source string', () => {
      const { service } = build();
      expect(() => service.validate('not-a-source', VALID_MEDIA_ID)).toThrow(MediaValidationError);
    });

    it('rejects a malformed mediaId (wrong length / uppercase / non-hex)', () => {
      const { service } = build();
      expect(() => service.validate('confluence', 'deadbeef')).toThrow(MediaValidationError);
      expect(() => service.validate('confluence', 'A'.repeat(64))).toThrow(MediaValidationError);
      expect(() => service.validate('confluence', 'g'.repeat(64))).toThrow(MediaValidationError);
    });
  });

  describe('getMedia', () => {
    it('happy path: resolves the agent endpoint and returns the fetched bytes', async () => {
      const { service, client } = build();
      client.fetchMedia.mockResolvedValueOnce({
        buffer: PNG_BYTES,
        contentType: 'image/png',
        etag: VALID_MEDIA_ID,
      });

      const result = await service.getMedia('confluence', VALID_MEDIA_ID, 'req-1');

      expect(result).toEqual({
        buffer: PNG_BYTES,
        contentType: 'image/png',
        etag: VALID_MEDIA_ID,
      });
      expect(client.fetchMedia).toHaveBeenCalledWith(
        'http://127.0.0.1:8888',
        VALID_MEDIA_ID,
        1000,
        'req-1',
        undefined,
      );
    });

    it('does not call the client when validation fails', async () => {
      const { service, client } = build();
      await expect(service.getMedia('not-a-source', VALID_MEDIA_ID)).rejects.toBeInstanceOf(
        MediaValidationError,
      );
      expect(client.fetchMedia).not.toHaveBeenCalled();
    });

    it('refuses an allowed source whose agent is not enabled, without a call', async () => {
      const client = { fetchMedia: jest.fn() } as unknown as jest.Mocked<MediaClient>;
      const agents = buildAgents();
      delete agents['jira'];
      const service = new MediaService(buildCfg(), agents, client);
      await expect(service.getMedia('jira', VALID_MEDIA_ID)).rejects.toBeInstanceOf(
        MediaValidationError,
      );
      expect(client.fetchMedia).not.toHaveBeenCalled();
    });

    it('maps upstream 404 to MediaNotFoundError', async () => {
      const { service, client } = build();
      client.fetchMedia.mockRejectedValueOnce(new MediaUpstreamHttpError(404));
      await expect(service.getMedia('confluence', VALID_MEDIA_ID)).rejects.toBeInstanceOf(
        MediaNotFoundError,
      );
    });

    it('maps other upstream HTTP errors to MediaUpstreamRejectedError', async () => {
      const { service, client } = build();
      client.fetchMedia.mockRejectedValueOnce(new MediaUpstreamHttpError(500));
      await expect(service.getMedia('confluence', VALID_MEDIA_ID)).rejects.toBeInstanceOf(
        MediaUpstreamRejectedError,
      );
    });

    it('propagates connection failures as MediaUpstreamUnreachableError', async () => {
      const { service, client } = build();
      client.fetchMedia.mockRejectedValueOnce(new MediaUpstreamUnreachableError());
      await expect(service.getMedia('confluence', VALID_MEDIA_ID)).rejects.toBeInstanceOf(
        MediaUpstreamUnreachableError,
      );
    });

    it('rejects a non-image Content-Type with MediaUpstreamRejectedError (502-mapped)', async () => {
      const { service, client } = build();
      client.fetchMedia.mockResolvedValueOnce({
        buffer: Buffer.from('not an image'),
        contentType: 'text/html',
        etag: VALID_MEDIA_ID,
      });
      await expect(service.getMedia('confluence', VALID_MEDIA_ID)).rejects.toBeInstanceOf(
        MediaUpstreamRejectedError,
      );
    });

    it('rejects a Content-Type / magic-bytes mismatch (spoofed PNG)', async () => {
      const { service, client } = build();
      client.fetchMedia.mockResolvedValueOnce({
        buffer: Buffer.from('<html>not a png</html>'),
        contentType: 'image/png',
        etag: VALID_MEDIA_ID,
      });
      await expect(service.getMedia('confluence', VALID_MEDIA_ID)).rejects.toBeInstanceOf(
        MediaUpstreamRejectedError,
      );
    });

    it('accepts SVG purely on Content-Type (no magic bytes to sniff)', async () => {
      const { service, client } = build();
      const svgBytes = Buffer.from('<svg xmlns="http://www.w3.org/2000/svg"></svg>', 'utf-8');
      client.fetchMedia.mockResolvedValueOnce({
        buffer: svgBytes,
        contentType: 'image/svg+xml',
        etag: VALID_MEDIA_ID,
      });
      const result = await service.getMedia('confluence', VALID_MEDIA_ID);
      expect(result.contentType).toBe('image/svg+xml');
    });
  });

  describe('thumbnail variants', () => {
    describe('parseVariantWidth', () => {
      it('accepts the allow-listed widths', () => {
        expect(parseVariantWidth('256')).toBe(256);
        expect(parseVariantWidth('512')).toBe(512);
      });

      it.each([undefined, '', 'abc', '0', '-256', '257', '99999', '256px'])(
        'ignores %p so the caller asks for the original instead of failing',
        (value) => {
          // A thumbnail is an optimization; an <img> that 400s is a broken page.
          // Unlisted widths are also what would fill the agent's render cache.
          expect(parseVariantWidth(value as unknown)).toBeUndefined();
        },
      );
    });

    it('forwards the width to the agent', async () => {
      const { service, client } = build();
      client.fetchMedia.mockResolvedValueOnce({
        buffer: PNG_BYTES,
        contentType: 'image/png',
        etag: `${VALID_MEDIA_ID}-w256`,
      });

      await service.getMedia('confluence', VALID_MEDIA_ID, 'req-1', 256);

      expect(client.fetchMedia).toHaveBeenCalledWith(
        'http://127.0.0.1:8888',
        VALID_MEDIA_ID,
        1000,
        'req-1',
        256,
      );
    });

    it("returns the agent's ETag, which says WHICH bytes came back", async () => {
      // The agent serves the original for a width it cannot use (svg, an
      // already-small source), so asking for one is no proof of getting one.
      const { service, client } = build();
      client.fetchMedia.mockResolvedValueOnce({
        buffer: PNG_BYTES,
        contentType: 'image/png',
        etag: VALID_MEDIA_ID,
      });

      const result = await service.getMedia('confluence', VALID_MEDIA_ID, 'req-1', 256);

      expect(result.etag).toBe(VALID_MEDIA_ID);
    });
  });
});

describe('revalidatedEtag', () => {
  const thumb = `${VALID_MEDIA_ID}-w256`;

  it('matches bare, quoted, weak and listed tags', () => {
    expect(revalidatedEtag(VALID_MEDIA_ID, VALID_MEDIA_ID)).toBe(VALID_MEDIA_ID);
    expect(revalidatedEtag(`"${VALID_MEDIA_ID}"`, VALID_MEDIA_ID)).toBe(VALID_MEDIA_ID);
    expect(revalidatedEtag(`W/"${VALID_MEDIA_ID}"`, VALID_MEDIA_ID)).toBe(VALID_MEDIA_ID);
    expect(revalidatedEtag(`"x" ,W/"${VALID_MEDIA_ID}"`, VALID_MEDIA_ID)).toBe(VALID_MEDIA_ID);
    expect(revalidatedEtag(['"x"', `"${VALID_MEDIA_ID}"`], VALID_MEDIA_ID)).toBe(VALID_MEDIA_ID);
  });

  it('does not match a missing header, another tag, a prefix or *', () => {
    expect(revalidatedEtag(undefined, VALID_MEDIA_ID)).toBeUndefined();
    expect(revalidatedEtag('"x"', VALID_MEDIA_ID)).toBeUndefined();
    expect(revalidatedEtag(`"${VALID_MEDIA_ID.slice(1)}"`, VALID_MEDIA_ID)).toBeUndefined();
    expect(revalidatedEtag('*', VALID_MEDIA_ID)).toBeUndefined();
  });

  it('accepts the thumbnail tag only for a ?w= request', () => {
    expect(revalidatedEtag(`"${thumb}"`, VALID_MEDIA_ID)).toBeUndefined();
    expect(revalidatedEtag(`"${thumb}"`, VALID_MEDIA_ID, 256)).toBe(thumb);
    expect(revalidatedEtag(`"${VALID_MEDIA_ID}"`, VALID_MEDIA_ID, 256)).toBe(VALID_MEDIA_ID);
    expect(revalidatedEtag(`"${VALID_MEDIA_ID}-w512"`, VALID_MEDIA_ID, 256)).toBeUndefined();
  });
});
