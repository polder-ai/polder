/**
 * MediaClient with fetch mocked: the contract v1 route `GET {endpoint}/v1/media/{mediaId}`
 * (ADR 0025), the thumbnail width, the agent's ETag, and the typed errors media.service.ts maps
 * (a 404 stays MediaUpstreamHttpError(404), a refused connection is unreachable).
 */

import { MediaClient, MediaUpstreamHttpError, MediaUpstreamUnreachableError } from './media.client';

const ENDPOINT = 'http://127.0.0.1:7777';
const MEDIA_ID = 'a'.repeat(64);
const PNG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

describe('MediaClient', () => {
  let fetchMock: jest.SpyInstance;
  const client = new MediaClient();

  beforeEach(() => {
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementation(() =>
      Promise.resolve(
        new Response(PNG, {
          status: 200,
          headers: { 'content-type': 'image/png', etag: `${MEDIA_ID}-w320` },
        }),
      ),
    );
  });

  afterEach(() => fetchMock.mockRestore());

  it('fetches the original from /v1/media/{mediaId}', async () => {
    const media = await client.fetchMedia(ENDPOINT, MEDIA_ID, 1000, 'req-1');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`${ENDPOINT}/v1/media/${MEDIA_ID}`);
    expect(init.method).toBe('GET');
    expect(media.buffer.equals(PNG)).toBe(true);
    expect(media.contentType).toBe('image/png');
  });

  it('asks for a thumbnail with ?w= and forwards the agent ETag', async () => {
    const media = await client.fetchMedia(ENDPOINT, MEDIA_ID, 1000, undefined, 320);
    expect(fetchMock.mock.calls[0]![0]).toBe(`${ENDPOINT}/v1/media/${MEDIA_ID}?w=320`);
    expect(media.etag).toBe(`${MEDIA_ID}-w320`);
  });

  it('throws MediaUpstreamHttpError with the status on a 404', async () => {
    fetchMock.mockImplementation(() => Promise.resolve(new Response('', { status: 404 })));
    const err: unknown = await client.fetchMedia(ENDPOINT, MEDIA_ID, 1000).catch((e) => e);
    expect(err).toBeInstanceOf(MediaUpstreamHttpError);
    expect((err as MediaUpstreamHttpError).status).toBe(404);
  });

  it('throws MediaUpstreamUnreachableError when the agent cannot be reached', async () => {
    fetchMock.mockImplementation(() => Promise.reject(new TypeError('fetch failed')));
    await expect(client.fetchMedia(ENDPOINT, MEDIA_ID, 1000)).rejects.toBeInstanceOf(
      MediaUpstreamUnreachableError,
    );
  });
});
