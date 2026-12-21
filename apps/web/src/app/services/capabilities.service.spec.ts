/**
 * Unit tests for `CapabilitiesService`.
 *
 * The capabilities load with a resource: nothing is requested until the
 * resource's load runs (`TestBed.tick()`), they default to empty until then,
 * the call is made once, and a failure keeps them empty.
 *
 * Roles and permissions: the access is published through
 * CURRENT_ACCESS, `blocked` follows `basis: 'none'` and `no_access_role`,
 * and the capabilities load again after a policy 403, on a gateway comeback
 * and when the tab becomes visible after more than a minute — the last two
 * only while roles are on, so nothing changes without them.
 *
 * Portable on purpose: plain stubs; only the visibility tests move the
 * clock, with a spy on Date.now.
 */

import { HttpErrorResponse } from '@angular/common/http';
import { TestBed } from '@angular/core/testing';
import type { CapabilitiesResponse, EffectiveAccess } from '@polder-ai/shared-types';
import { Observable, Subject, of, throwError } from 'rxjs';

import { AGENT_REGISTRY, CURRENT_ACCESS, injectReportAccessDenied } from './access.util';
import { ApiService } from './api.service';
import { ASSISTANT_NAME } from './assistant.util';
import { CAPABILITIES_STALE_MS, CapabilitiesService } from './capabilities.service';
import { GATEWAY_RECONNECTS } from './gateway-reconnect.util';

const NONE: CapabilitiesResponse = {};

const ACCESS: EffectiveAccess = {
  basis: 'role',
  roles: [{ id: 'r-fin', label: 'Finance' }],
  sources: ['filesystem'],
  features: { localChat: true, documents: false },
  unavailable: [],
};

const NO_ACCESS: EffectiveAccess = {
  ...ACCESS,
  basis: 'none',
  roles: [],
  sources: [],
  features: { localChat: false, documents: false },
};

/** Lets the resource's promise-based hand-over settle. */
const settle = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 0));

describe('CapabilitiesService', () => {
  let calls: number;
  let response: () => Observable<CapabilitiesResponse>;

  beforeEach(() => {
    calls = 0;
    const api: Pick<ApiService, 'getCapabilities'> = {
      getCapabilities: () => {
        calls += 1;
        return response();
      },
    };
    TestBed.configureTestingModule({ providers: [{ provide: ApiService, useValue: api }] });
  });

  it('reports empty capabilities until they arrive', () => {
    const answer = new Subject<CapabilitiesResponse>();
    response = () => answer.asObservable();
    const svc = TestBed.inject(CapabilitiesService);

    expect(svc.capabilities()).toEqual(NONE);
  });

  it('loads the capabilities once', async () => {
    const answer = new Subject<CapabilitiesResponse>();
    response = () => answer.asObservable();
    const svc = TestBed.inject(CapabilitiesService);

    TestBed.tick();
    expect(calls).toBe(1);
    answer.next({ access: ACCESS });
    await settle();

    expect(svc.capabilities()).toEqual({ access: ACCESS });
    TestBed.tick();
    expect(calls).toBe(1);
  });

  it('publishes the assistant name and keeps it when a later load fails', async () => {
    const answers = [
      () => of<CapabilitiesResponse>({ assistantName: 'Fien' }),
      () => throwError(() => new Error('caps boom')),
    ];
    response = () => answers[Math.min(calls - 1, answers.length - 1)]!();
    const svc = TestBed.inject(CapabilitiesService);
    const name = TestBed.inject(ASSISTANT_NAME);
    expect(name()).toBeNull();

    TestBed.tick();
    await settle();
    expect(name()).toBe('Fien');

    svc.reload();
    TestBed.tick();
    await settle();
    expect(calls).toBe(2);
    expect(name()).toBe('Fien');
  });

  it('publishes the enabled agents of the registry (ADR 0025)', async () => {
    const agents = [
      { id: 'confluence', displayName: 'Confluence wiki' },
      { id: 'wiki', displayName: 'Team wiki' },
    ];
    response = () => of<CapabilitiesResponse>({ assistantName: 'Fien', agents });
    TestBed.inject(CapabilitiesService);
    const registry = TestBed.inject(AGENT_REGISTRY);
    expect(registry()).toBeNull();

    TestBed.tick();
    await settle();
    expect(registry()).toEqual(agents);
  });

  it('leaves the assistant name unknown when the gateway sends none', async () => {
    response = () => of<CapabilitiesResponse>({ assistantName: '  ' });
    TestBed.inject(CapabilitiesService);

    TestBed.tick();
    await settle();
    expect(TestBed.inject(ASSISTANT_NAME)()).toBeNull();
  });

  it('keeps empty capabilities when the call fails', async () => {
    response = () => throwError(() => new Error('caps boom'));
    const svc = TestBed.inject(CapabilitiesService);

    TestBed.tick();
    await settle();

    expect(calls).toBe(1);
    expect(svc.capabilities()).toEqual(NONE);
  });
});

function caps(access?: EffectiveAccess): CapabilitiesResponse {
  return access ? { access } : {};
}

describe('CapabilitiesService — roles and permissions', () => {
  let calls: number;
  let answers: (() => Observable<CapabilitiesResponse>)[];

  /** The next answers, in order; the last one repeats. */
  function answer(...next: (() => Observable<CapabilitiesResponse>)[]): void {
    answers = next;
    calls = 0;
  }

  async function load(): Promise<CapabilitiesService> {
    const svc = TestBed.inject(CapabilitiesService);
    TestBed.tick();
    await settle();
    return svc;
  }

  async function reload(svc: CapabilitiesService): Promise<void> {
    svc.reload();
    TestBed.tick();
    await settle();
  }

  let total: number;

  beforeEach(() => {
    calls = 0;
    total = 0;
    answers = [() => of(caps())];
    const api: Pick<ApiService, 'getCapabilities'> = {
      getCapabilities: () => {
        const next = answers[Math.min(calls, answers.length - 1)]!;
        calls += 1;
        total += 1;
        return next();
      },
    };
    TestBed.configureTestingModule({ providers: [{ provide: ApiService, useValue: api }] });
  });

  it('publishes the access: undefined until loaded, null without roles, else the access', async () => {
    const current = TestBed.inject(CURRENT_ACCESS);
    expect(current()).toBeUndefined();

    const svc = await load();
    expect(svc.access()).toBeNull();
    expect(svc.blocked()).toBe(false);

    answer(() => of(caps(ACCESS)));
    await reload(svc);
    expect(current()).toEqual(ACCESS);
  });

  it('loads again after every policy 403 somewhere in the app', async () => {
    answer(() => of(caps(ACCESS)));
    const svc = await load();
    const report = TestBed.runInInjectionContext(() => injectReportAccessDenied());
    expect(total).toBe(1);

    answer(() => of(caps({ ...ACCESS, sources: [] })));
    report({ statusCode: 403, code: 'source_not_granted', message: '', source: 'filesystem' });
    TestBed.tick();
    await settle();

    expect(total).toBe(2);
    expect(svc.access()?.sources).toEqual([]);
  });

  it('blocks on basis none, and on a no_access_role 403 until a load says otherwise', async () => {
    answer(() => of(caps(NO_ACCESS)));
    const svc = await load();
    expect(svc.blocked()).toBe(true);

    answer(() => of(caps(ACCESS)));
    await reload(svc);
    expect(svc.blocked()).toBe(false);

    // The reload the denial triggers is still in flight: blocked at once.
    const pending = new Subject<CapabilitiesResponse>();
    answer(() => pending.asObservable());
    const report = TestBed.runInInjectionContext(() => injectReportAccessDenied());
    report({ statusCode: 403, code: 'no_access_role', message: '' });
    TestBed.tick();
    expect(svc.blocked()).toBe(true);

    pending.next(caps(ACCESS));
    await settle();
    expect(svc.blocked()).toBe(false);
  });

  it('counts a no_access_role answer to the capabilities call itself as blocked, not broken', async () => {
    answer(() =>
      throwError(
        () =>
          new HttpErrorResponse({
            status: 403,
            error: { statusCode: 403, code: 'no_access_role', message: 'No access.' },
          }),
      ),
    );
    const svc = await load();

    expect(svc.blocked()).toBe(true);
    expect(svc.capabilities()).toEqual(NONE);
  });

  it('keeps the last capabilities when a later load fails', async () => {
    answer(
      () => of(caps(ACCESS)),
      () => throwError(() => new Error('gateway blip')),
    );
    const svc = await load();
    await reload(svc);

    expect(total).toBe(2);
    expect(svc.capabilities()).toEqual(caps(ACCESS));
    expect(svc.access()).toEqual(ACCESS);
  });

  it('loads again on a gateway comeback while roles are on', async () => {
    answer(() => of(caps(ACCESS)));
    await load();
    const reconnects = TestBed.inject(GATEWAY_RECONNECTS);

    reconnects.update((n) => n + 1);
    TestBed.tick();
    await settle();

    expect(total).toBe(2);
  });

  it('does not load again on a gateway comeback after a successful load without roles', async () => {
    await load();
    const reconnects = TestBed.inject(GATEWAY_RECONNECTS);

    reconnects.update((n) => n + 1);
    TestBed.tick();
    await settle();

    expect(total).toBe(1);
  });

  describe('when the tab becomes visible again', () => {
    let hidden: boolean;
    let now: number;

    function setHidden(value: boolean): void {
      hidden = value;
      document.dispatchEvent(new Event('visibilitychange'));
    }

    beforeEach(() => {
      hidden = true;
      now = Date.parse('2026-09-29T10:00:00Z');
      Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
      vi.spyOn(Date, 'now').mockImplementation(() => now);
    });

    afterEach(() => {
      Reflect.deleteProperty(document, 'hidden');
      vi.restoreAllMocks();
    });

    it('loads again when the last load is more than a minute old', async () => {
      answer(() => of(caps(ACCESS)));
      await load();

      now += CAPABILITIES_STALE_MS + 1;
      setHidden(false);
      TestBed.tick();
      await settle();

      expect(total).toBe(2);
    });

    it('keeps a load of under a minute', async () => {
      answer(() => of(caps(ACCESS)));
      await load();

      now += CAPABILITIES_STALE_MS - 1_000;
      setHidden(false);
      TestBed.tick();
      await settle();

      expect(total).toBe(1);
    });

    it('does nothing without roles, or while the tab is hidden', async () => {
      await load();
      now += CAPABILITIES_STALE_MS * 10;
      setHidden(false);
      TestBed.tick();
      await settle();
      expect(total).toBe(1);

      answer(() => of(caps(ACCESS)));
      setHidden(true);
      TestBed.tick();
      await settle();
      expect(total).toBe(1);
    });
  });
});
