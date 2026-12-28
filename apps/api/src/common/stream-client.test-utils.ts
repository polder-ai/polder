/**
 * A client that can leave halfway through a streamed answer, which supertest cannot: it only
 * resolves once the response has ended. Imported only from *.spec.ts files.
 */

import { request } from 'node:http';
import type { AddressInfo } from 'node:net';

import type { INestApplication } from '@nestjs/common';
import { Observable, type Subscriber } from 'rxjs';

export interface StreamClient {
  /** What has arrived so far. */
  text(): string;
  /** True once the server ended the response; stays false after `leave()`. */
  ended(): boolean;
  /** Closes the connection, as Stop, a reload or a closed tab does. */
  leave(): void;
}

/** POSTs `body` as JSON to `path` on `app`, which must be listening. */
export function openStream(
  app: INestApplication,
  path: string,
  body: Record<string, unknown>,
  headers: Record<string, string> = {},
): StreamClient {
  let text = '';
  let ended = false;
  const { port } = app.getHttpServer().address() as AddressInfo;
  const req = request(
    {
      host: '127.0.0.1',
      port,
      path,
      method: 'POST',
      agent: false,
      headers: { 'content-type': 'application/json', ...headers },
    },
    (res) => {
      res.setEncoding('utf8');
      res.on('data', (chunk: string) => (text += chunk));
      res.on('end', () => (ended = true));
      res.on('error', () => undefined);
    },
  );
  req.on('error', () => undefined);
  req.end(JSON.stringify(body));
  return { text: () => text, ended: () => ended, leave: () => req.destroy() };
}

/** Polls until `condition` holds; throws, naming `what`, when it does not within `timeoutMs`. */
export async function until(
  what: string,
  condition: () => boolean | Promise<boolean>,
  timeoutMs = 15_000,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!(await condition())) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for: ${what}`);
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

/** An Observable that runs `produce` and notes in `log` when it completes and is torn down. */
export function recorded<T>(
  log: string[],
  produce: (subscriber: Subscriber<T>) => void,
): Observable<T> {
  return new Observable<T>((subscriber) => {
    log.push('subscribed');
    subscriber.add(() => log.push('teardown'));
    produce(subscriber);
  });
}
