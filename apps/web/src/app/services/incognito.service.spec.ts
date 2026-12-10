/**
 * IncognitoService with the real ChatService (#252): the toggle's offer, a new
 * session that always starts an empty conversation, questions that go to the
 * session's route with the question only, leaving that asks first when there is
 * content, the heartbeat, the leave beacon, an expired session, and nothing in
 * web storage or the console.
 *
 * The gateway and threads are stubs; CapabilitiesService is real.
 */

import { HttpErrorResponse } from '@angular/common/http';
import { signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type {
  CapabilitiesResponse,
  IncognitoAskRequest,
  IncognitoSession,
  IncognitoSessionResponse,
  StreamEvent,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';
import { EMPTY, type Observable, Subject, of, throwError } from 'rxjs';

import { ApiService } from './api.service';
import { ChatService } from './chat.service';
import { IncognitoService } from './incognito.service';
import { ThreadsService } from './threads.service';

const settle = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 0));

const SID = '11111111-1111-4111-8111-111111111111';

function session(): IncognitoSession {
  return {
    id: SID,
    createdAt: 1,
    idleSecondsLeft: 1800,
    heartbeatSeconds: 30,
    uploads: [],
    totalBytes: 0,
  };
}

const AVAILABLE: CapabilitiesResponse = {
  incognito: { available: true, idleMinutes: 30, maxBytes: 1024 },
};

const GONE = new HttpErrorResponse({
  status: 404,
  error: { statusCode: 404, code: 'incognito_session_not_found', message: 'gone' },
});

describe('IncognitoService', () => {
  let capabilities: CapabilitiesResponse;
  let normalQuestions: number;
  let incognitoQuestions: { sid: string; body: IncognitoAskRequest }[];
  let ended: string[];
  let heartbeat: () => Observable<IncognitoSessionResponse>;
  let create: () => Observable<IncognitoSessionResponse>;
  let selected: (string | null)[];
  let streamEvents: Subject<StreamEvent>;

  async function start(first: CapabilitiesResponse): Promise<IncognitoService> {
    capabilities = first;
    const svc = TestBed.inject(IncognitoService);
    TestBed.inject(ChatService);
    TestBed.tick();
    await settle();
    return svc;
  }

  beforeEach(() => {
    normalQuestions = 0;
    incognitoQuestions = [];
    ended = [];
    selected = [];
    streamEvents = new Subject<StreamEvent>();
    heartbeat = () => of({ session: session() });
    create = () => of({ session: session() });
    const api: Partial<ApiService> = {
      getCapabilities: () => of(capabilities),
      streamChat: () => {
        normalQuestions += 1;
        return EMPTY;
      },
      streamIncognitoChat: (sid: string, body: IncognitoAskRequest) => {
        incognitoQuestions.push({ sid, body });
        return streamEvents.asObservable();
      },
      createIncognitoSession: () => create(),
      endIncognitoSession: (sid: string) => {
        ended.push(sid);
        return of(undefined);
      },
      incognitoHeartbeat: () => heartbeat(),
      incognitoEndBeaconUrl: (sid: string) => `/api/incognito/sessions/${sid}/end`,
    };
    const active = signal<string | null>('t-1');
    const threads: Partial<ThreadsService> = {
      activeThreadId: active.asReadonly(),
      selectThread: (id: string | null) => {
        selected.push(id);
        active.set(id);
      },
      loadDetail: (): Observable<ThreadDetailResponse> => EMPTY,
      onChatDoneWithThread: () => {
        throw new Error('an incognito answer must not touch the thread list');
      },
      refresh: () => undefined,
    };
    TestBed.configureTestingModule({
      providers: [
        { provide: ApiService, useValue: api },
        { provide: ThreadsService, useValue: threads },
      ],
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('is offered only when the capabilities say it is available', async () => {
    const svc = await start({});
    expect(svc.offered()).toBe(false);
    await svc.start();
    expect(svc.active()).toBe(false);
  });

  it('starts an empty conversation without a thread and asks with the question only', async () => {
    const svc = await start(AVAILABLE);
    const chat = TestBed.inject(ChatService);
    await svc.start();
    expect(svc.active()).toBe(true);
    expect(chat.incognito()).toBe(true);
    expect(selected).toEqual([null]);
    expect(chat.messages()).toEqual([]);

    chat.submit('private question');
    streamEvents.next({ type: 'token', text: 'answer' });
    streamEvents.next({
      type: 'done',
      citations: [],
      snippets: [],
      thread: { threadId: 't-9', title: 'x', created: true },
    } as unknown as StreamEvent);
    streamEvents.complete();

    expect(normalQuestions).toBe(0);
    expect(incognitoQuestions).toEqual([{ sid: SID, body: { question: 'private question' } }]);
    expect(chat.messages().map((m) => m.role)).toEqual(['user', 'assistant']);
  });

  it('leaves without asking while empty, and asks first once there is a question', async () => {
    const svc = await start(AVAILABLE);
    const chat = TestBed.inject(ChatService);
    await svc.start();
    await expect(svc.requestLeave()).resolves.toBe(true);
    expect(ended).toEqual([SID]);

    await svc.start();
    chat.submit('private question');
    const no = svc.requestLeave();
    expect(svc.confirmOpen()).toBe(true);
    svc.answerLeave(false);
    await expect(no).resolves.toBe(false);
    expect(svc.active()).toBe(true);

    const yes = svc.requestLeave();
    svc.answerLeave(true);
    await expect(yes).resolves.toBe(true);
    expect(ended).toEqual([SID, SID]);
    expect(svc.active()).toBe(false);
    expect(chat.incognito()).toBe(false);
    expect(chat.messages()).toEqual([]);
  });

  it('sends heartbeats and says so when the gateway no longer knows the session', async () => {
    vi.useFakeTimers();
    let beats = 0;
    heartbeat = () => {
      beats += 1;
      return beats === 1 ? of({ session: session() }) : throwError(() => GONE);
    };
    capabilities = AVAILABLE;
    const svc = TestBed.inject(IncognitoService);
    TestBed.tick();
    await vi.advanceTimersByTimeAsync(0);
    await svc.start();
    TestBed.inject(ChatService).submit('private question');

    await vi.advanceTimersByTimeAsync(30_000);
    expect(beats).toBe(1);
    expect(svc.active()).toBe(true);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(beats).toBe(2);
    expect(svc.active()).toBe(false);
    expect(svc.notice()).toEqual({ key: 'errors.api.incognito_session_not_found' });
    expect(TestBed.inject(ChatService).messages()).toEqual([]);
  });

  it('sends the leave beacon when the page goes away', async () => {
    const beacon = vi.fn(() => true);
    Object.defineProperty(window.navigator, 'sendBeacon', { value: beacon, configurable: true });
    const svc = await start(AVAILABLE);
    window.dispatchEvent(new Event('pagehide'));
    expect(beacon).not.toHaveBeenCalled();
    await svc.start();
    window.dispatchEvent(new Event('pagehide'));
    expect(beacon).toHaveBeenCalledWith(`/api/incognito/sessions/${SID}/end`);
  });

  it('writes nothing to web storage or the console', async () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    const warn = vi.spyOn(console, 'warn');
    const log = vi.spyOn(console, 'log');
    const svc = await start(AVAILABLE);
    const chat = TestBed.inject(ChatService);
    await svc.start();
    chat.submit('private question');
    streamEvents.next({
      type: 'error',
      source: 'filesystem',
      code: 'stream_failed',
      message: 'private',
    });
    streamEvents.complete();
    svc.leave();
    expect(setItem).not.toHaveBeenCalled();
    expect(warn).not.toHaveBeenCalled();
    expect(log).not.toHaveBeenCalled();
  });

  describe('races that would save an incognito question as a normal chat', () => {
    it('sends no question while the session is being created', async () => {
      const created = new Subject<IncognitoSessionResponse>();
      create = () => created.asObservable();
      const svc = await start(AVAILABLE);
      const chat = TestBed.inject(ChatService);
      void svc.start();
      await settle();
      expect(svc.starting()).toBe(true);

      chat.submit('meant for incognito');
      expect(normalQuestions).toBe(0);
      expect(chat.messages()).toEqual([]);

      created.next({ session: session() });
      created.complete();
      chat.submit('meant for incognito');
      expect(normalQuestions).toBe(0);
      expect(incognitoQuestions).toEqual([{ sid: SID, body: { question: 'meant for incognito' } }]);
    });

    it('lets questions go again when the session could not be created', async () => {
      create = () => throwError(() => new HttpErrorResponse({ status: 503 }));
      const svc = await start(AVAILABLE);
      const chat = TestBed.inject(ChatService);
      await svc.start();
      expect(svc.starting()).toBe(false);
      chat.submit('a normal question');
      expect(normalQuestions).toBe(1);
    });

    it('empties the composer when the chat is left or has ended', async () => {
      const svc = await start(AVAILABLE);
      const chat = TestBed.inject(ChatService);
      await svc.start();
      expect(chat.composerRestore()).toBeNull();
      svc.leave();
      const afterLeave = chat.composerRestore();
      expect(afterLeave?.value).toBe('');

      heartbeat = () => throwError(() => GONE);
      vi.useFakeTimers();
      await svc.start();
      await vi.advanceTimersByTimeAsync(30_000);
      expect(svc.active()).toBe(false);
      expect(chat.composerRestore()?.value).toBe('');
      expect(chat.composerRestore()!.tick).toBeGreaterThan(afterLeave!.tick);
    });

    it('ends a session that arrives after the page or chat was left', async () => {
      const created = new Subject<IncognitoSessionResponse>();
      create = () => created.asObservable();
      const svc = await start(AVAILABLE);
      const chat = TestBed.inject(ChatService);
      void svc.start();
      await settle();
      svc.leave();
      expect(svc.starting()).toBe(false);

      created.next({ session: session() });
      created.complete();
      expect(ended).toEqual([SID]);
      expect(svc.active()).toBe(false);
      expect(chat.incognito()).toBe(false);
      chat.submit('a normal question');
      expect(normalQuestions).toBe(1);
    });
  });
});
