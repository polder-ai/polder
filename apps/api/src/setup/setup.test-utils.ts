/**
 * Test helper: a fake run-all control channel on 127.0.0.1 (a random port), with the checks of
 * tools/control_channel.py that matter to a client: no Origin header, the Host header, the
 * bearer token, and an X-Polder-Proof for a valid X-Polder-Nonce on every answer, refusals
 * included. Routes answer what the test sets in `routes`. Imported only from *.spec.ts files.
 */

import { createServer, type IncomingHttpHeaders, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';

import { channelProof } from './control-channel.client';

export const FAKE_TOKEN = 'T'.repeat(43);

export interface FakeRequest {
  method: string;
  path: string;
  headers: IncomingHttpHeaders;
  body: unknown;
}

export interface FakeAnswer {
  status: number;
  body?: unknown;
  /** Raw text instead of JSON. */
  raw?: string;
  headers?: Record<string, string>;
  /** Never answer (for timeouts). */
  hang?: boolean;
}

export type FakeRoute = (req: FakeRequest) => FakeAnswer;

export interface FakeChannel {
  port: number;
  url: string;
  /** Every request, in order, including the unauthorized proof check. */
  requests: FakeRequest[];
  /** `METHOD /path` → answer; a path with `*` matches one segment. */
  routes: Map<string, FakeRoute>;
  /** Give a wrong proof (a program squatting on the port). */
  wrongProof: boolean;
  close(): Promise<void>;
}

function matches(pattern: string, key: string): boolean {
  const re = new RegExp(
    '^' +
      pattern
        .split('*')
        .map((p) => p.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
        .join('[^/]+') +
      '$',
  );
  return re.test(key);
}

export async function startFakeChannel(token: string = FAKE_TOKEN): Promise<FakeChannel> {
  const channel: Omit<FakeChannel, 'port' | 'url' | 'close'> = {
    requests: [],
    routes: new Map(),
    wrongProof: false,
  };
  const pending = new Set<() => void>();
  const server: Server = createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on('data', (c: Buffer) => chunks.push(c));
    req.on('end', () => {
      const text = Buffer.concat(chunks).toString('utf8');
      const record: FakeRequest = {
        method: req.method ?? '',
        path: req.url ?? '',
        headers: req.headers,
        body: text ? (JSON.parse(text) as unknown) : undefined,
      };
      channel.requests.push(record);
      const send = (answer: FakeAnswer): void => {
        if (answer.hang) {
          pending.add(() => res.destroy());
          return;
        }
        const payload = answer.raw ?? JSON.stringify(answer.body ?? {});
        const headers: Record<string, string> = {
          'Content-Type': 'application/json; charset=utf-8',
          ...(answer.headers ?? {}),
        };
        const nonce = req.headers['x-polder-nonce'];
        if (typeof nonce === 'string' && /^[0-9a-f]{32,128}$/.test(nonce)) {
          headers['X-Polder-Proof'] = channel.wrongProof
            ? channelProof('another-token-entirely', nonce)
            : channelProof(token, nonce);
        }
        res.writeHead(answer.status, headers);
        res.end(payload);
      };
      if (req.headers.origin !== undefined) {
        send({ status: 403, body: { error: 'browser requests are not accepted' } });
        return;
      }
      if (req.headers.host !== `127.0.0.1:${port}`) {
        send({ status: 403, body: { error: 'unexpected Host header' } });
        return;
      }
      if (req.headers.authorization !== `Bearer ${token}`) {
        send({ status: 401, body: { error: 'missing or wrong token' } });
        return;
      }
      const key = `${record.method} ${record.path.split('?', 1)[0]}`;
      for (const [pattern, route] of channel.routes) {
        if (matches(pattern, key)) {
          send(route(record));
          return;
        }
      }
      send({ status: 404, body: { error: `${key} is not a control route` } });
    });
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = (server.address() as AddressInfo).port;
  return Object.assign(channel, {
    port,
    url: `http://127.0.0.1:${port}`,
    close: async () => {
      for (const drop of pending) drop();
      await new Promise<void>((resolve) => server.close(() => resolve()));
    },
  });
}

/** The authorized requests only (not the proof check). */
export function authorized(channel: FakeChannel): FakeRequest[] {
  return channel.requests.filter((r) => r.headers.authorization !== undefined);
}
