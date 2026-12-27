/**
 * CommandHealthService with fetch mocked: what counts as up, the request it sends, the cache per
 * service with its shared request, and that a failure is a "no" and never an error.
 */

import type { AgentConfig } from '../config/configuration';

import {
  CommandHealthService,
  HEALTH_FAILURE_TTL_MS,
  HEALTH_PROBE_TIMEOUT_MS,
  HEALTH_TTL_MS,
} from './command-health.service';

const JIRA: AgentConfig = {
  id: 'jira',
  displayName: 'Jira issues',
  contract: '1.0',
  capabilities: ['search'],
  authTokenEnv: null,
  endpoint: 'http://127.0.0.1:7002',
  timeoutMs: 30_000,
  topK: 8,
};
const HEALTHY = { status: 'ok', agent: 'jira', version: '1.2.3', contract: '1.0' };

describe('CommandHealthService', () => {
  let fetchMock: jest.SpyInstance;
  let answer: () => Response | Promise<Response>;
  let now: number;
  let service: CommandHealthService;

  beforeEach(() => {
    now = 1_000_000;
    jest.spyOn(Date, 'now').mockImplementation(() => now);
    answer = () => Response.json(HEALTHY);
    fetchMock = jest.spyOn(globalThis, 'fetch').mockImplementation(async () => answer());
    service = new CommandHealthService({ endpoint: 'http://127.0.0.1:8001' });
  });

  afterEach(() => jest.restoreAllMocks());

  it('asks /healthz with the request id, no redirects and a short timeout', async () => {
    const timeout = jest.spyOn(AbortSignal, 'timeout');
    expect(await service.agentUp(JIRA, 'req-1')).toBe(true);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://127.0.0.1:7002/healthz');
    expect(init).toMatchObject({ method: 'GET', redirect: 'error' });
    expect(new Headers(init.headers).get('x-request-id')).toBe('req-1');
    expect(timeout).toHaveBeenCalledWith(HEALTH_PROBE_TIMEOUT_MS);
  });

  it.each<[string, () => Response]>([
    ['another agent', () => Response.json({ ...HEALTHY, agent: 'wiki' })],
    ['another contract', () => Response.json({ ...HEALTHY, contract: '2.0' })],
    ['an error status', () => Response.json(HEALTHY, { status: 503 })],
    ['a body that is not JSON', () => new Response('<html>')],
    [
      'no connection',
      () => {
        throw new TypeError('fetch failed');
      },
    ],
  ])('an agent is not up with %s', async (_name, respond) => {
    answer = respond;
    expect(await service.agentUp(JIRA)).toBe(false);
  });

  it.each<[unknown, boolean]>([
    [{ modelLoaded: true }, true],
    [{ modelLoaded: false }, false],
    [{ modelLoaded: 'yes' }, false],
    [null, false],
  ])('the model behind %j is loaded: %s', async (body, loaded) => {
    answer = () => Response.json(body);
    expect(await service.modelLoaded()).toBe(loaded);
    expect(String(fetchMock.mock.calls[0][0])).toBe('http://127.0.0.1:8001/healthz');
  });

  it('shares one request and keeps a yes for its time', async () => {
    await Promise.all([service.agentUp(JIRA), service.agentUp(JIRA)]);
    now += HEALTH_TTL_MS - 1;
    await service.agentUp(JIRA);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    now += 1;
    await service.agentUp(JIRA);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('asks again sooner after a no', async () => {
    answer = () => new Response('', { status: 503 });
    expect(await service.agentUp(JIRA)).toBe(false);
    answer = () => Response.json(HEALTHY);
    now += HEALTH_FAILURE_TTL_MS - 1;
    expect(await service.agentUp(JIRA)).toBe(false);
    now += 1;
    expect(await service.agentUp(JIRA)).toBe(true);
  });
});
