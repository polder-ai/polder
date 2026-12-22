/**
 * `SuggestionsService`: when the topics load, load again, and go. The user, the
 * access and the gateway comeback are set through their own tokens; ApiService
 * is a stub whose answers each test hands out.
 */

import { signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type { EffectiveAccess, SuggestionsResponse } from '@polder-ai/shared-types';
import { Subject } from 'rxjs';

import { CURRENT_ACCESS } from './access.util';
import { ApiService } from './api.service';
import { AuthService, type SessionUser } from './auth.service';
import { GATEWAY_RECONNECTS } from './gateway-reconnect.util';
import { SUGGESTIONS_STALE_MS, SuggestionsService, topicsOf } from './suggestions.service';

const ALEX: SessionUser = { sub: 'alex', authorized: true, admin: false };
const SAM: SessionUser = { sub: 'sam', authorized: true, admin: false };

function access(sources: string[]): EffectiveAccess {
  return {
    basis: 'role',
    roles: [{ id: 'r-1', label: 'Finance' }],
    sources,
    features: { localChat: true, documents: true },
    unavailable: [],
  };
}

const answer = (...names: string[]): SuggestionsResponse => ({
  topics: names.map((name) => ({ source: 'filesystem', name })),
});

describe('SuggestionsService', () => {
  const user = signal<SessionUser | null>(null);
  const enabled = signal(false);
  const loading = signal(false);
  let calls: Subject<SuggestionsResponse>[];
  let service: SuggestionsService;

  async function settle(): Promise<void> {
    for (let i = 0; i < 3; i++) {
      TestBed.tick();
      await Promise.resolve();
    }
  }

  async function reply(response: SuggestionsResponse): Promise<void> {
    calls.at(-1)!.next(response);
    calls.at(-1)!.complete();
    await settle();
  }

  const names = (): string[] => service.topics().map((t) => t.name);

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    user.set(null);
    enabled.set(false);
    loading.set(false);
    calls = [];
    TestBed.configureTestingModule({
      providers: [
        {
          provide: ApiService,
          useValue: {
            getSuggestions: () => {
              calls.push(new Subject());
              return calls.at(-1)!.asObservable();
            },
          },
        },
        { provide: AuthService, useValue: { user, enabled, loading } },
      ],
    });
    service = TestBed.inject(SuggestionsService);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('asks nothing until the user and the access are known, then once', async () => {
    loading.set(true);
    await settle();
    TestBed.inject(CURRENT_ACCESS).set(null);
    await settle();
    expect(calls).toHaveLength(0);
    loading.set(false);
    await settle();
    expect(calls).toHaveLength(1);
    expect(names()).toEqual([]);
    await reply(answer('leave'));
    expect(names()).toEqual(['leave']);
    expect(calls).toHaveLength(1);
  });

  it('asks nothing while a sign-in is needed', async () => {
    enabled.set(true);
    TestBed.inject(CURRENT_ACCESS).set(null);
    await settle();
    expect(calls).toHaveLength(0);
  });

  it('never shows the topics of the previous user', async () => {
    enabled.set(true);
    user.set(ALEX);
    TestBed.inject(CURRENT_ACCESS).set(null);
    await settle();
    await reply(answer('salaries'));
    expect(names()).toEqual(['salaries']);

    user.set(SAM);
    expect(names()).toEqual([]);
    await settle();
    expect(names()).toEqual([]);
    expect(calls).toHaveLength(2);
    await reply(answer('leave'));
    expect(names()).toEqual(['leave']);

    user.set(null);
    await settle();
    expect(names()).toEqual([]);
    expect(calls).toHaveLength(2);
  });

  it('drops an answer that arrives after the user changed', async () => {
    user.set(ALEX);
    TestBed.inject(CURRENT_ACCESS).set(null);
    await settle();
    user.set(SAM);
    await settle();
    calls[0]!.next(answer('salaries'));
    await settle();
    expect(names()).toEqual([]);
  });

  it('loads again when the access changes, not when the same access loads again', async () => {
    const current = TestBed.inject(CURRENT_ACCESS);
    current.set(access(['filesystem', 'jira']));
    await settle();
    await reply(answer('leave'));
    current.set(access(['filesystem', 'jira']));
    await settle();
    expect(calls).toHaveLength(1);
    current.set(access(['jira']));
    expect(names()).toEqual([]);
    await settle();
    expect(calls).toHaveLength(2);
  });

  it('loads again when the gateway comes back', async () => {
    TestBed.inject(CURRENT_ACCESS).set(null);
    await settle();
    await reply(answer('leave'));
    TestBed.inject(GATEWAY_RECONNECTS).update((n) => n + 1);
    await settle();
    expect(calls).toHaveLength(2);
  });

  it('refreshes old topics for a new chat, and keeps them meanwhile', async () => {
    TestBed.inject(CURRENT_ACCESS).set(null);
    await settle();
    await reply(answer('leave'));
    vi.setSystemTime(Date.now() + SUGGESTIONS_STALE_MS);
    service.refreshIfStale();
    await settle();
    expect(calls).toHaveLength(1);
    vi.setSystemTime(Date.now() + 1);
    service.refreshIfStale();
    await settle();
    expect(calls).toHaveLength(2);
    expect(names()).toEqual(['leave']);
  });

  it('has no topics after a failure, and tries again for the next new chat', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    TestBed.inject(CURRENT_ACCESS).set(null);
    await settle();
    calls[0]!.error(new Error('down'));
    await settle();
    expect(names()).toEqual([]);
    expect(warn).toHaveBeenCalledOnce();
    service.refreshIfStale();
    await settle();
    expect(calls).toHaveLength(2);
    await reply(answer('leave'));
    expect(names()).toEqual(['leave']);
  });
});

describe('topicsOf', () => {
  it('leaves out what is malformed', () => {
    expect(topicsOf(null)).toEqual([]);
    expect(topicsOf({ topics: 'x' })).toEqual([]);
    expect(
      topicsOf({
        topics: [
          null,
          { source: '', name: 'a' },
          { source: 'jira', name: ' ' },
          { source: 'jira', name: 'x'.repeat(61) },
          { source: 'filesystem', name: 'HR', names: { nl: 'personeel', en: 4 }, latest: 'soon' },
          { source: 'filesystem', name: 'IT', latest: '2026-03-01' },
        ],
      }),
    ).toEqual([
      { source: 'filesystem', name: 'HR', names: { nl: 'personeel' } },
      { source: 'filesystem', name: 'IT', names: {}, latest: '2026-03-01' },
    ]);
  });

  it('takes at most twelve', () => {
    const topics = Array.from({ length: 20 }, (_, i) => ({ source: 'jira', name: `t${i}` }));
    expect(topicsOf({ topics })).toHaveLength(12);
  });
});
