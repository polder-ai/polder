/**
 * ControlChannelClient against a fake run-all control channel on loopback: the proof check
 * before the token is sent, the bearer token, no Origin header, the error mapping (HTTP status,
 * a wrong proof, a redirect, not JSON, too large, no answer, a timeout), and the environment
 * rules for POLDER_CONTROL_URL and POLDER_CONTROL_TOKEN. The token never shows in a string.
 */

import { createServer } from 'node:net';
import { inspect } from 'node:util';

import {
  channelProof,
  ControlChannelClient,
  ControlChannelHttpError,
  ControlChannelTimeoutError,
  ControlChannelUnavailableError,
  ControlChannelUntrustedError,
  controlChannelFromEnv,
  loopbackPort,
} from './control-channel.client';
import { authorized, FAKE_TOKEN, type FakeChannel, startFakeChannel } from './setup.test-utils';

describe('channelProof', () => {
  it('matches polder_sdk.runfile.channel_proof', () => {
    // python -c "from polder_sdk.runfile import channel_proof;
    //            print(channel_proof('T'*43, '0123456789abcdef0123456789abcdef'))"
    expect(channelProof('T'.repeat(43), '0123456789abcdef0123456789abcdef')).toBe(
      'f78ee45dcb35a09054f3f232916afd1ed8a68996cb318411c7ed3b06319f2bc6',
    );
  });
});

describe('controlChannelFromEnv', () => {
  it('is null without a problem when run-all set nothing', () => {
    expect(controlChannelFromEnv({})).toEqual({ endpoint: null, problem: null });
  });

  it('reads the loopback URL and the token', () => {
    expect(
      controlChannelFromEnv({
        POLDER_CONTROL_URL: 'http://127.0.0.1:41234',
        POLDER_CONTROL_TOKEN: FAKE_TOKEN,
      }),
    ).toEqual({ endpoint: { port: 41234, token: FAKE_TOKEN } });
  });

  it.each([
    ['only the URL', { POLDER_CONTROL_URL: 'http://127.0.0.1:41234' }],
    ['only the token', { POLDER_CONTROL_TOKEN: FAKE_TOKEN }],
    ['a short token', { POLDER_CONTROL_URL: 'http://127.0.0.1:1', POLDER_CONTROL_TOKEN: 'abc' }],
    [
      'a token with a space',
      { POLDER_CONTROL_URL: 'http://127.0.0.1:1', POLDER_CONTROL_TOKEN: `${FAKE_TOKEN} x` },
    ],
    [
      'another host',
      { POLDER_CONTROL_URL: 'http://example.com:80', POLDER_CONTROL_TOKEN: FAKE_TOKEN },
    ],
  ])('refuses %s, without the token in the problem', (_label, env) => {
    const lookup = controlChannelFromEnv(env);
    expect(lookup.endpoint).toBeNull();
    expect(lookup.problem).toEqual(expect.any(String));
    expect(lookup.problem).not.toContain(FAKE_TOKEN);
  });

  it.each([
    'https://127.0.0.1:41234',
    'http://localhost:41234',
    'http://[::1]:41234',
    'http://192.0.2.10:41234',
    'http://127.0.0.1',
    'http://127.0.0.1:41234/status',
    'http://127.0.0.1:41234/?x=1',
    'http://user:pw@127.0.0.1:41234',
    'http://127.0.0.1:0',
    'http://127.0.0.1:70000',
    'not a url',
  ])('loopbackPort refuses %s', (raw) => {
    expect(loopbackPort(raw)).toBeNull();
  });

  it('loopbackPort accepts a trailing slash', () => {
    expect(loopbackPort('http://127.0.0.1:41234/')).toBe(41234);
  });
});

describe('ControlChannelClient', () => {
  let channel: FakeChannel;

  beforeEach(async () => {
    channel = await startFakeChannel();
  });

  afterEach(async () => {
    await channel.close();
  });

  const client = (timeoutMs?: number): ControlChannelClient =>
    new ControlChannelClient({ port: channel.port, token: FAKE_TOKEN }, { timeoutMs });

  it('checks the proof without the token first, then sends the token on every request', async () => {
    channel.routes.set('GET /status', () => ({ status: 200, body: { mode: 'setup' } }));
    channel.routes.set('POST /jobs', (req) => ({
      status: 202,
      body: { id: 'j1', kind: (req.body as { kind: string }).kind, state: 'running' },
    }));
    const c = client();
    expect(await c.status()).toEqual({ mode: 'setup' });
    expect(await c.startJob('hardware', {})).toEqual({
      id: 'j1',
      kind: 'hardware',
      state: 'running',
    });

    const [probe, ...rest] = channel.requests;
    expect(probe).toMatchObject({ method: 'GET', path: '/status' });
    expect(probe!.headers.authorization).toBeUndefined();
    expect(rest).toHaveLength(2);
    for (const req of rest) {
      expect(req.headers.authorization).toBe(`Bearer ${FAKE_TOKEN}`);
      expect(req.headers.origin).toBeUndefined();
      expect(req.headers['x-polder-nonce']).toMatch(/^[0-9a-f]{32}$/);
    }
    // A fresh nonce per request.
    const nonces = channel.requests.map((r) => r.headers['x-polder-nonce']);
    expect(new Set(nonces).size).toBe(nonces.length);
    expect(rest[1]).toMatchObject({
      path: '/jobs',
      body: { kind: 'hardware', args: {} },
    });
    expect(rest[1]!.headers['content-type']).toBe('application/json');
  });

  it('never sends the token to a listener without the proof', async () => {
    channel.wrongProof = true;
    channel.routes.set('GET /status', () => ({ status: 200, body: {} }));
    await expect(client().status()).rejects.toBeInstanceOf(ControlChannelUntrustedError);
    expect(authorized(channel)).toHaveLength(0);
  });

  it('passes a 409 through with the channel text', async () => {
    channel.routes.set('POST /jobs', () => ({
      status: 409,
      body: { error: 'another job is running: download-models' },
    }));
    const err = await client()
      .startJob('download-models', { profile: 'cpu-16gb', accept_licenses: [] })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ControlChannelHttpError);
    expect((err as ControlChannelHttpError).status).toBe(409);
    expect((err as ControlChannelHttpError).channelMessage).toBe(
      'another job is running: download-models',
    );
  });

  it('maps 400 and 404 to ControlChannelHttpError, with control characters removed', async () => {
    channel.routes.set('POST /jobs', () => ({ status: 400, body: { error: 'bad\npath\u0000' } }));
    const err = (await client()
      .startJob('import-pack', {})
      .catch((e: unknown) => e)) as ControlChannelHttpError;
    expect(err.status).toBe(400);
    expect(err.channelMessage).toBe('bad path ');
    const missing = (await client()
      .getJob('nope')
      .catch((e: unknown) => e)) as ControlChannelHttpError;
    expect(missing.status).toBe(404);
  });

  it('treats a redirect as untrusted and does not follow it', async () => {
    channel.routes.set('GET /status', () => ({
      status: 302,
      headers: { Location: 'http://example.com/' },
    }));
    await expect(client().status()).rejects.toBeInstanceOf(ControlChannelUntrustedError);
    expect(channel.requests.every((r) => r.path === '/status')).toBe(true);
  });

  it('treats an answer that is not a JSON object as untrusted', async () => {
    channel.routes.set('GET /status', () => ({ status: 200, raw: '<html>' }));
    await expect(client().status()).rejects.toBeInstanceOf(ControlChannelUntrustedError);
    channel.routes.set('GET /status', () => ({ status: 200, raw: '[1,2]' }));
    await expect(client().status()).rejects.toBeInstanceOf(ControlChannelUntrustedError);
  });

  it('refuses an answer larger than the limit', async () => {
    channel.routes.set('GET /status', () => ({
      status: 200,
      body: { pad: 'x'.repeat(1024 * 1024 + 10) },
    }));
    await expect(client().status()).rejects.toBeInstanceOf(ControlChannelUntrustedError);
  });

  it('refuses a body larger than the channel takes (16 KiB), before sending', async () => {
    channel.routes.set('POST /jobs', () => ({ status: 202, body: {} }));
    await expect(
      client().startJob('filesystem-root', { path: 'x'.repeat(17_000) }),
    ).rejects.toBeInstanceOf(ControlChannelUntrustedError);
    expect(authorized(channel)).toHaveLength(0);
  });

  it('sends a body of several kilobytes', async () => {
    channel.routes.set('POST /jobs', () => ({
      status: 202,
      body: { id: 'j1', kind: 'download-models', state: 'running' },
    }));
    const licenses = Array.from({ length: 32 }, (_, i) => `LicenseRef-${'x'.repeat(150)}-${i}`);
    await client().startJob('download-models', { profile: 'cpu-16gb', accept_licenses: licenses });
    expect(authorized(channel)).toHaveLength(1);
  });

  it('times out when the channel does not answer', async () => {
    channel.routes.set('GET /jobs/*', () => ({ status: 200, hang: true }));
    const c = client(200);
    await expect(c.getJob('j1')).rejects.toBeInstanceOf(ControlChannelTimeoutError);
  });

  it('is unavailable when nothing listens on the port', async () => {
    const free = await new Promise<number>((resolve) => {
      const probe = createServer();
      probe.listen(0, '127.0.0.1', () => {
        const { port } = probe.address() as { port: number };
        probe.close(() => resolve(port));
      });
    });
    const c = new ControlChannelClient({ port: free, token: FAKE_TOKEN });
    await expect(c.status()).rejects.toBeInstanceOf(ControlChannelUnavailableError);
  });

  it('answers /index with its status instead of throwing', async () => {
    channel.routes.set('POST /index', () => ({ status: 409, body: { error: 'no agent' } }));
    expect(await client().index()).toEqual({ status: 409, body: { error: 'no agent' } });
  });

  it('never shows the token', () => {
    const c = client();
    expect(String(c)).not.toContain(FAKE_TOKEN);
    expect(inspect(c)).not.toContain(FAKE_TOKEN);
    expect(JSON.stringify({ c })).not.toContain(FAKE_TOKEN);
  });
});
