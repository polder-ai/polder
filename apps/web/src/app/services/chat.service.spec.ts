/**
 * Unit tests for `ChatService` streaming.
 *
 * Covers the streaming happy path, abort-and-replace behaviour, the
 * cancel() flow, fixed gateway answers, and the error states with their
 * translation keys. Capabilities bootstrap is HTTP-based and uses an
 * Observable stub.
 */

import { TestBed } from '@angular/core/testing';
import { Observable, Subject, of, throwError } from 'rxjs';
import type { Mocked } from 'vitest';
import type {
  AgentSource,
  AskRequest,
  CapabilitiesResponse,
  StoredAsk,
  StreamErrorCode,
  StreamEvent,
  Thread,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';

import { ApiService, StreamHttpError } from './api.service';
import { LANG_STORAGE_KEY } from '../i18n/i18n.config';
import { LanguageService } from '../i18n/language.service';
import { ChatNotReadyError, ChatService, type SubmitGate } from './chat.service';
import { ThreadsService } from './threads.service';

/**
 * A non-fatal error of one agent. The gateway sends none today (a failed agent ends up in
 * `meta.agentErrors`), but the contract allows an agent source; the web app keys the "source
 * skipped" notice on the source, so the code here is one this web app does not know.
 */
function agentError(source: AgentSource, message: string): StreamEvent {
  return { type: 'error', source, code: 'agent_failed' as StreamErrorCode, message };
}

/** What the gateway sends when no agent returned a snippet, before its `no_results` answer. */
const NO_SOURCES_REACHED: StreamEvent = {
  type: 'error',
  source: 'gateway',
  code: 'no_sources_reached',
  message: 'No sources reached: every agent failed or returned nothing.',
};

interface PendingStream {
  subject: Subject<StreamEvent>;
  signal: AbortSignal;
  aborted: boolean;
}

describe('ChatService (streaming)', () => {
  let pending: PendingStream[];
  let capsSubject: Subject<CapabilitiesResponse>;
  let apiSpy: Mocked<
    Pick<
      ApiService,
      | 'ask'
      | 'getCapabilities'
      | 'health'
      | 'streamChat'
      | 'listThreads'
      | 'getThread'
      | 'createThread'
      | 'renameThread'
      | 'deleteThread'
    >
  >;
  let threadsStub: Mocked<
    Pick<ThreadsService, 'onChatDoneWithThread' | 'loadDetail' | 'refresh' | 'adoptThread'>
  > & {
    activeThreadId: () => string | null;
  };
  let activeId: string | null;
  beforeEach(() => {
    pending = [];
    activeId = null;
    capsSubject = new Subject<CapabilitiesResponse>();
    apiSpy = {
      ask: vi.fn(),
      getCapabilities: vi.fn(),
      health: vi.fn(),
      streamChat: vi.fn(),
      listThreads: vi.fn(),
      getThread: vi.fn(),
      createThread: vi.fn(),
      renameThread: vi.fn(),
      deleteThread: vi.fn(),
    };
    apiSpy.getCapabilities.mockReturnValue(capsSubject.asObservable());
    apiSpy.streamChat.mockImplementation((_req: AskRequest, signal: AbortSignal) => {
      const subject = new Subject<StreamEvent>();
      const entry: PendingStream = { subject, signal, aborted: signal.aborted };
      signal.addEventListener('abort', () => {
        entry.aborted = true;
      });
      pending.push(entry);
      return new Observable<StreamEvent>((sub) => {
        const inner = subject.subscribe(sub);
        return () => inner.unsubscribe();
      });
    });

    threadsStub = {
      onChatDoneWithThread: vi.fn(),
      loadDetail: vi.fn(),
      refresh: vi.fn(),
      adoptThread: vi.fn(),
      // Signal-shaped getter consumed by ChatService, backed by our mutable state.
      activeThreadId: () => activeId,
    };
    threadsStub.loadDetail.mockReturnValue(
      of({
        thread: { id: 't1', title: 't1', createdAt: 0, updatedAt: 0, messageCount: 0 },
        messages: [],
      }),
    );

    TestBed.configureTestingModule({
      providers: [
        ChatService,
        { provide: ApiService, useValue: apiSpy },
        { provide: ThreadsService, useValue: threadsStub },
      ],
    });
  });

  it('streams happy-path: phase updates, tokens append, done marks finished', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});

    svc.submit('hello');
    expect(svc.streaming()).toBe(true);
    expect(svc.messages().length).toBe(2);
    expect(svc.messages()[0].role).toBe('user');
    expect(svc.messages()[1].role).toBe('assistant');
    expect(svc.messages()[1].streaming).toBe(true);

    const stream = pending[0]!.subject;
    stream.next({ type: 'phase', phase: 'gateway.start' });
    expect(svc.phase()).toBe('gateway.start');

    stream.next({ type: 'token', text: 'Hi ' });
    stream.next({ type: 'token', text: 'there' });
    expect(svc.messages()[1].content).toBe('Hi there');

    stream.next({
      type: 'done',
      citations: [],
      snippets: [],
      meta: { requestId: 'r1', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
    });
    stream.complete();

    expect(svc.streaming()).toBe(false);
    expect(svc.messages()[1].streaming).toBe(false);
    expect(svc.messages()[1].content).toBe('Hi there');
  });

  it('cancel() aborts the stream and marks the assistant message as cancelled', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});

    svc.submit('hello');
    pending[0]!.subject.next({ type: 'token', text: 'partial' });
    expect(svc.messages()[1].content).toBe('partial');

    svc.cancel();
    expect(pending[0]!.aborted).toBe(true);
    expect(svc.streaming()).toBe(false);
    const assistant = svc.messages()[1];
    expect(assistant.role).toBe('assistant');
    expect(assistant.cancelled).toBe(true);
    expect(assistant.streaming).toBe(false);
    expect(assistant.content).toBe('partial');
  });

  it('abort-and-replace: a second submit() while streaming cancels the first', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});

    svc.submit('first');
    pending[0]!.subject.next({ type: 'token', text: 'a' });

    svc.submit('second');
    expect(pending.length).toBe(2);
    expect(pending[0]!.aborted).toBe(true);

    // The first assistant placeholder should be marked cancelled with its
    // partial content intact; a fresh user+assistant pair should follow.
    const msgs = svc.messages();
    expect(msgs.filter((m) => m.role === 'user').length).toBe(2);
    const firstAssistant = msgs.find((m) => m.role === 'assistant' && m.cancelled);
    expect(firstAssistant).toBeTruthy();
    expect(firstAssistant!.content).toBe('a');
    expect(svc.streaming()).toBe(true);
  });

  it('fatal stream error drops the assistant placeholder for one inline error block', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});

    svc.submit('hello');
    pending[0]!.subject.next({
      type: 'error',
      source: 'fatal',
      code: 'stream_failed',
      message: 'gateway exploded',
    });

    expect(svc.streaming()).toBe(false);
    expect(svc.error()).toBe('gateway exploded');
    // One error block only: the inline one, not also an error bubble (#272).
    expect(svc.messages().map((m) => m.role)).toEqual(['user']);
    expect(svc.errorState()).toEqual({
      kind: 'fatal',
      text: { key: 'errors.stream.stream_failed' },
      detail: 'gateway exploded',
    });
  });

  it('a context overflow shows its own text, not "answer model not available" (#318)', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});

    svc.submit('hello');
    pending[0]!.subject.next({
      type: 'error',
      source: 'fusion',
      code: 'fusion_context_overflow',
      message: 'too much text',
    });

    expect(svc.streaming()).toBe(false);
    expect(svc.messages().map((m) => m.role)).toEqual(['user']);
    expect(svc.errorState()).toEqual({
      kind: 'fatal',
      text: { key: 'errors.stream.fusion_context_overflow' },
      detail: 'too much text',
    });
  });

  it('a busy model shows its own text with a retry, not "answer model not available" (#300)', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});

    svc.submit('hello');
    pending[0]!.subject.next({
      type: 'error',
      source: 'fusion',
      code: 'fusion_busy',
      message: 'busy',
    });

    expect(svc.streaming()).toBe(false);
    expect(svc.messages().map((m) => m.role)).toEqual(['user']);
    expect(svc.errorState()).toEqual({
      kind: 'fatal',
      text: { key: 'errors.stream.fusion_busy' },
      detail: 'busy',
    });
  });

  it('a 429 before the stream starts is a fatal state with the rate-limit text', () => {
    apiSpy.streamChat.mockReturnValue(
      throwError(() => new StreamHttpError(429, { statusCode: 429, code: 'rate_limited' })),
    );
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});
    svc.submit('hello');

    expect(svc.errorState()?.text).toEqual({ key: 'errors.rate_limited' });
    expect(svc.messages().map((m) => m.role)).toEqual(['user']);
  });

  it('marks a fixed gateway answer with its answer code', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});
    svc.submit('hello');
    const stream = pending[0]!.subject;
    stream.next({ type: 'token', text: 'No relevant information found.' });
    stream.next({
      type: 'done',
      citations: [],
      snippets: [],
      answerCode: 'no_results',
      meta: { requestId: 'r1', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
    });
    stream.complete();

    expect(svc.messages()[1].answerCode).toBe('no_results');
  });

  describe('interrupted answers (generation stopped mid-answer)', () => {
    const snippet = {
      id: 'conf-1',
      source: 'confluence' as const,
      title: 'Dynamo',
      url: 'http://x',
      score: 1,
      text: 't',
      metadata: {},
    };

    function startWithTokens(svc: ChatService): Subject<StreamEvent> {
      capsSubject.next({});
      svc.submit('what do you know about dynamo?');
      const stream = pending[0]!.subject;
      stream.next({ type: 'token', text: 'Project Dynamo is ' });
      stream.next({ type: 'token', text: 'a' });
      return stream;
    }

    it('marks the answer interrupted on a done event with interrupted: true', () => {
      const svc = TestBed.inject(ChatService);
      const stream = startWithTokens(svc);
      stream.next({
        type: 'done',
        citations: [],
        snippets: [snippet],
        interrupted: true,
        meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
      });
      stream.complete();

      const assistant = svc.messages()[1];
      expect(assistant.role).toBe('assistant');
      expect(assistant.content).toBe('Project Dynamo is a');
      expect(assistant.interrupted).toBe(true);
      expect(assistant.streaming).toBe(false);
      expect(assistant.snippets).toEqual([snippet]);
      expect(svc.errorState()).toBeNull();
    });

    it('leaves a complete answer unmarked', () => {
      const svc = TestBed.inject(ChatService);
      const stream = startWithTokens(svc);
      stream.next({
        type: 'done',
        citations: [],
        snippets: [snippet],
        meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
      });
      stream.complete();
      expect(svc.messages()[1].interrupted).toBeUndefined();
    });

    it('keeps the partial text on a fusion error instead of "not available"', () => {
      const svc = TestBed.inject(ChatService);
      const stream = startWithTokens(svc);
      stream.next({
        type: 'error',
        source: 'fusion',
        code: 'fusion_error',
        message: 'aborted due to timeout',
      });

      const assistant = svc.messages()[1];
      expect(assistant.role).toBe('assistant');
      expect(assistant.content).toBe('Project Dynamo is a');
      expect(assistant.interrupted).toBe(true);
      expect(svc.errorState()).toBeNull();
      expect(svc.streaming()).toBe(false);
      expect(pending[0]!.aborted).toBe(true);
    });

    it('keeps the partial text on a fatal error but still offers a retry', () => {
      const svc = TestBed.inject(ChatService);
      const stream = startWithTokens(svc);
      stream.next({
        type: 'error',
        source: 'fatal',
        code: 'stream_failed',
        message: 'network reset',
      });

      const assistant = svc.messages()[1];
      expect(assistant.role).toBe('assistant');
      expect(assistant.content).toBe('Project Dynamo is a');
      expect(assistant.interrupted).toBe(true);
      expect(svc.messages().map((m) => m.role)).toEqual(['user', 'assistant']);
      expect(svc.errorState()!.kind).toBe('fatal');
    });

    it('marks the answer uncited on a done event with uncited: true (issue #26)', () => {
      const svc = TestBed.inject(ChatService);
      const stream = startWithTokens(svc);
      stream.next({
        type: 'done',
        citations: [],
        snippets: [snippet],
        uncited: true,
        meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
      });
      stream.complete();

      const assistant = svc.messages()[1];
      expect(assistant.uncited).toBe(true);
      expect(assistant.streaming).toBe(false);
      expect(assistant.interrupted).toBeUndefined();
    });

    it('leaves an answer without the flag unmarked', () => {
      const svc = TestBed.inject(ChatService);
      const stream = startWithTokens(svc);
      stream.next({
        type: 'done',
        citations: [{ snippetId: 'conf-1', positions: [0] }],
        snippets: [snippet],
        meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
      });
      stream.complete();
      expect(svc.messages()[1].uncited).toBeUndefined();
    });

    it('restores the uncited flag when a thread is reloaded', () => {
      threadsStub.loadDetail.mockReturnValue(
        of({
          thread: { id: 't1', title: 't1', createdAt: 0, updatedAt: 0, messageCount: 2 },
          messages: [
            { id: 'u1', threadId: 't1', role: 'user', content: 'q', createdAt: 1 },
            {
              id: 'a1',
              threadId: 't1',
              role: 'assistant',
              content: 'unsourced',
              createdAt: 2,
              uncited: true,
            },
          ],
        }),
      );
      const svc = TestBed.inject(ChatService);
      svc.loadThread('t1');

      const [user, assistant] = svc.messages();
      expect(user.uncited).toBeUndefined();
      expect(assistant.uncited).toBe(true);
    });

    it('restores the interrupted flag when a thread is reloaded', () => {
      threadsStub.loadDetail.mockReturnValue(
        of({
          thread: { id: 't1', title: 't1', createdAt: 0, updatedAt: 0, messageCount: 2 },
          messages: [
            { id: 'u1', threadId: 't1', role: 'user', content: 'q', createdAt: 1 },
            {
              id: 'a1',
              threadId: 't1',
              role: 'assistant',
              content: 'half',
              createdAt: 2,
              interrupted: true,
            },
          ],
        }),
      );
      const svc = TestBed.inject(ChatService);
      svc.loadThread('t1');

      const [user, assistant] = svc.messages();
      expect(user.interrupted).toBeUndefined();
      expect(assistant.interrupted).toBe(true);
    });
  });

  it('non-fatal errors do not end the stream', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});

    svc.submit('hello');
    pending[0]!.subject.next(agentError('jira', 'jira agent down'));
    pending[0]!.subject.next({ type: 'token', text: 'still works' });
    expect(svc.streaming()).toBe(true);
    expect(svc.messages()[1].content).toBe('still works');
  });

  it('ignores empty submits', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});
    svc.submit('   ');
    expect(svc.messages().length).toBe(0);
    expect(apiSpy.streamChat).not.toHaveBeenCalled();
  });

  it('defaults capabilities to empty (nothing gated) when bootstrap fails', () => {
    apiSpy.getCapabilities.mockReturnValue(throwError(() => new Error('caps boom')));
    const svc = TestBed.inject(ChatService);
    expect(svc.capabilities()).toEqual({});
  });

  it('passes threadId on the AskRequest when an active thread is selected', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});
    activeId = 'thr-7';
    svc.submit('hi');
    const callArgs = apiSpy.streamChat.mock.lastCall!;
    expect(callArgs[0]).toEqual(expect.objectContaining({ question: 'hi', threadId: 'thr-7' }));
  });

  describe('projects', () => {
    const PROJECTS_ON: CapabilitiesResponse = {
      projects: { available: true, maxFileSizeMb: 25, allowedExtensions: ['pdf'] },
    };
    const PROJECT_ID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';

    /** The service with `caps` loaded: the resource subscribes after the first tick, asynchronously. */
    async function serviceWith(caps: CapabilitiesResponse): Promise<ChatService> {
      const svc = TestBed.inject(ChatService);
      TestBed.tick();
      await new Promise<void>((resolve) => setTimeout(resolve));
      capsSubject.next(caps);
      TestBed.tick();
      return svc;
    }

    it('sends the chosen project as projectId, and never sources', async () => {
      const svc = await serviceWith(PROJECTS_ON);
      svc.selectProject(PROJECT_ID);
      activeId = 'thr-7';
      svc.submit('hi');
      const req = apiSpy.streamChat.mock.lastCall![0];
      expect(req).toEqual({ question: 'hi', threadId: 'thr-7', projectId: PROJECT_ID });
      expect('sources' in req).toBe(false);
    });

    it('goes back to the normal request when the project is cleared', async () => {
      const svc = await serviceWith(PROJECTS_ON);
      svc.selectProject(PROJECT_ID);
      svc.selectProject(null);
      svc.submit('hi');
      expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({ question: 'hi' });
    });

    it('sends no projectId while projects are unavailable, whatever was chosen', async () => {
      const svc = await serviceWith({ projects: { ...PROJECTS_ON.projects!, available: false } });
      svc.selectProject(PROJECT_ID);
      expect(svc.projectId()).toBeNull();
      svc.submit('hi');
      expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({ question: 'hi' });
    });

    it('drops the choice when the gateway no longer knows the project', async () => {
      apiSpy.streamChat.mockReturnValue(
        throwError(() => new StreamHttpError(404, { statusCode: 404, code: 'project_not_found' })),
      );
      const svc = await serviceWith(PROJECTS_ON);
      svc.selectProject(PROJECT_ID);
      svc.submit('hi');
      expect(svc.errorState()?.text).toEqual({ key: 'errors.api.project_not_found' });
      expect(svc.projectId()).toBeNull();
    });

    describe('calculations (#319)', () => {
      const CALC_ON: CapabilitiesResponse = {
        projects: { ...PROJECTS_ON.projects!, calculate: true },
      };

      it("sends mode 'calculate' with the project, and only for that question", async () => {
        const svc = await serviceWith(CALC_ON);
        svc.selectProject(PROJECT_ID);
        svc.submit('average price?', 'calculate');
        expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({
          question: 'average price?',
          projectId: PROJECT_ID,
          mode: 'calculate',
          language: 'en',
        });
        svc.submit('and the notes?');
        expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({
          question: 'and the notes?',
          projectId: PROJECT_ID,
        });
      });

      it('sends the page language with a calculation, so its texts and numbers follow it', async () => {
        TestBed.inject(LanguageService).set('nl');
        const svc = await serviceWith(CALC_ON);
        svc.selectProject(PROJECT_ID);
        svc.submit('gemiddelde prijs?', 'calculate');
        expect(apiSpy.streamChat.mock.lastCall![0]).toMatchObject({
          mode: 'calculate',
          language: 'nl',
        });
        localStorage.removeItem(LANG_STORAGE_KEY);
      });

      it('keeps the reading progress of the calculation, and clears it when the answer ends', async () => {
        const svc = await serviceWith(CALC_ON);
        svc.selectProject(PROJECT_ID);
        svc.submit('average price?', 'calculate');
        const stream = pending[0]!.subject;
        stream.next({ type: 'phase', phase: 'calculation.start', meta: {} });
        expect(svc.progress()).toBeNull();
        stream.next({ type: 'phase', phase: 'calculation.reading', meta: { done: 7, total: 13 } });
        expect(svc.phase()).toBe('calculation.reading');
        expect(svc.progress()).toEqual({ done: 7, total: 13 });
        stream.next({ type: 'phase', phase: 'calculation.reading', meta: { done: 'x' } });
        expect(svc.progress()).toBeNull();
        stream.next({
          type: 'done',
          citations: [],
          snippets: [],
          meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 0 },
        });
        stream.complete();
        expect(svc.progress()).toBeNull();
      });

      it('retries a failed calculation as a calculation', async () => {
        const svc = await serviceWith(CALC_ON);
        svc.selectProject(PROJECT_ID);
        svc.submit('average price?', 'calculate');
        pending[0]!.subject.next({
          type: 'error',
          source: 'fatal',
          code: 'calculation_busy',
          message: 'busy',
        });
        expect(svc.errorState()?.text).toEqual({ key: 'errors.stream.calculation_busy' });
        svc.retryLast();
        expect(apiSpy.streamChat.mock.lastCall![0]).toMatchObject({ mode: 'calculate' });
      });

      it.each([
        [429, 'calculation_busy'],
        [409, 'calculation_unavailable'],
      ])('shows the refusal %i %s that comes before the stream', async (status, code) => {
        apiSpy.streamChat.mockReturnValue(
          throwError(() => new StreamHttpError(status, { statusCode: status, code })),
        );
        const svc = await serviceWith(CALC_ON);
        svc.selectProject(PROJECT_ID);
        svc.submit('average price?', 'calculate');
        expect(svc.errorState()?.text).toEqual({ key: `errors.api.${code}` });
        // The project stays chosen: only a missing project drops it.
        expect(svc.projectId()).toBe(PROJECT_ID);
      });
    });

    it('shows a skipped project by its own name', async () => {
      const svc = await serviceWith(PROJECTS_ON);
      svc.selectProject(PROJECT_ID);
      svc.submit('hi');
      pending[0]!.subject.next({
        type: 'error',
        // The contract's ErrorEvent source does not list `project` yet.
        source: 'project' as AgentSource,
        code: 'agent_failed' as StreamErrorCode,
        message: 'project search failed',
      });
      expect(svc.errorState()?.kind).toBe('agent-skipped');
      expect(svc.errorState()?.source).toBe('project');
    });
  });

  it('on DoneEvent with a thread payload, refreshes threads and aligns active id', () => {
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});
    svc.submit('hi');
    pending[0]!.subject.next({
      type: 'done',
      citations: [],
      snippets: [],
      meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
      thread: { threadId: 'thr-new', messageId: 'msg-1' },
    });
    expect(threadsStub.onChatDoneWithThread).toHaveBeenCalledWith('thr-new');
  });

  describe('where an answer is stored, for a rating (#299)', () => {
    const DONE: StreamEvent = {
      type: 'done',
      citations: [],
      snippets: [],
      meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
      thread: { threadId: 'thr-new', messageId: 'msg-1' },
    };

    it('knows it of a new answer once that is stored, and keeps the rating', () => {
      const svc = TestBed.inject(ChatService);
      svc.submit('hi');
      expect(svc.messages()[1]!.stored).toBeUndefined();
      pending[0]!.subject.next(DONE);
      expect(svc.messages().map((m) => m.stored)).toEqual([undefined, DONE.thread]);

      const rating = { rating: 'up', shared: false } as const;
      svc.recordFeedback('another', rating);
      expect(svc.messages()[1]!.feedback).toBeUndefined();
      svc.recordFeedback('msg-1', rating);
      expect(svc.messages()[1]!.feedback).toEqual(rating);
      svc.recordFeedback('msg-1', null);
      expect(svc.messages()[1]!.feedback).toBeUndefined();
    });

    it('never has it in an incognito chat', () => {
      const stream = new Subject<StreamEvent>();
      Object.assign(apiSpy, { streamIncognitoChat: () => stream });
      Object.assign(threadsStub, { selectThread: vi.fn() });
      const svc = TestBed.inject(ChatService);
      svc.enterIncognito('s1', () => undefined);
      svc.submit('q');
      stream.next(DONE);
      expect(svc.messages()[1]!.streaming).toBe(false);
      expect(svc.messages()[1]!.stored).toBeUndefined();
    });

    it('takes it and the rating from a chat that is opened again', () => {
      const feedback = { rating: 'down', reason: 'wrong', shared: false } as const;
      const base = { threadId: 't1', content: 'x', createdAt: 1 };
      threadsStub.loadDetail.mockReturnValue(
        of({
          thread: { id: 't1', title: 't1', createdAt: 0, updatedAt: 0, messageCount: 2 },
          messages: [
            { ...base, id: 'u1', role: 'user' },
            { ...base, id: 'a1', role: 'assistant', feedback },
          ],
        }),
      );
      const svc = TestBed.inject(ChatService);
      svc.loadThread('t1');
      const [question, answer] = svc.messages();
      expect(question!.stored).toBeUndefined();
      expect(answer).toMatchObject({ stored: { threadId: 't1', messageId: 'a1' }, feedback });
    });
  });

  it.each(['fusion_error', 'fusion_unavailable', 'fusion_context_overflow'] as const)(
    'on a %s that names the stored thread, binds to it like a done (#318)',
    (code) => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hi');
      pending[0]!.subject.next({
        type: 'error',
        source: 'fusion',
        code,
        message: 'no answer',
        threadId: 'thr-new',
      });
      expect(threadsStub.onChatDoneWithThread).toHaveBeenCalledWith('thr-new');
      expect(svc.streaming()).toBe(false);
      expect(svc.errorState()).not.toBeNull();
    },
  );

  describe('files of a chat (#413)', () => {
    function deferred(): {
      gate: SubmitGate;
      resolve: (ok: boolean) => void;
      signal: () => AbortSignal;
    } {
      let resolve: (ok: boolean) => void = () => undefined;
      let seen: AbortSignal | null = null;
      const gate: SubmitGate = (signal) => {
        seen = signal;
        return new Promise<boolean>((r) => (resolve = r));
      };
      return { gate, resolve: (ok) => resolve(ok), signal: () => seen! };
    }

    it('shows the question at once and sends it only when the files are ready', async () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      activeId = 'thr-1';
      const wait = deferred();
      svc.submit('What does the contract say?', 'answer', wait.gate);
      expect(svc.messages().map((m) => m.role)).toEqual(['user', 'assistant']);
      expect(svc.messages()[0]!.content).toBe('What does the contract say?');
      expect(svc.waitingForFiles()).toBe(true);
      expect(svc.streaming()).toBe(true);
      expect(apiSpy.streamChat).not.toHaveBeenCalled();

      wait.resolve(true);
      await Promise.resolve();
      expect(svc.waitingForFiles()).toBe(false);
      expect(apiSpy.streamChat).toHaveBeenCalledTimes(1);
      expect(apiSpy.streamChat.mock.calls[0]![0]).toEqual({
        question: 'What does the contract say?',
        threadId: 'thr-1',
      });
      // The same placeholder takes the answer.
      pending[0]!.subject.next({ type: 'token', text: 'It says' });
      expect(svc.messages().map((m) => m.content)).toEqual([
        'What does the contract say?',
        'It says',
      ]);
    });

    it('Stop ends the wait: nothing is sent, and the question goes back into the composer', async () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      const wait = deferred();
      svc.submit('hello', 'answer', wait.gate);
      svc.cancel();
      expect(wait.signal().aborted).toBe(true);
      expect(svc.streaming()).toBe(false);
      expect(svc.waitingForFiles()).toBe(false);
      // The unsent question leaves the screen; the user gets it back to edit or send.
      expect(svc.messages()).toEqual([]);
      expect(svc.composerRestore()?.value).toBe('hello');
      wait.resolve(true);
      await Promise.resolve();
      expect(apiSpy.streamChat).not.toHaveBeenCalled();
    });

    it('Stop on a streaming answer still keeps it, cancelled (no question given back)', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hello');
      svc.cancel();
      expect(svc.messages()[1]!.cancelled).toBe(true);
      expect(svc.composerRestore()).toBeNull();
    });

    it('a new chat drops the waiting question on purpose: the user went elsewhere', async () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      const wait = deferred();
      const surface = svc.surface();
      svc.submit('hello', 'answer', wait.gate);
      svc.clearForNewChat();
      expect(wait.signal().aborted).toBe(true);
      expect(svc.surface()).not.toBe(surface);
      expect(svc.messages()).toEqual([]);
      expect(svc.composerRestore()).toBeNull();
      wait.resolve(true);
      await Promise.resolve();
      expect(apiSpy.streamChat).not.toHaveBeenCalled();
    });

    it('another thread drops the waiting question too', async () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      const wait = deferred();
      svc.submit('hello', 'answer', wait.gate);
      svc.loadThread('t1');
      expect(wait.signal().aborted).toBe(true);
      expect(svc.composerRestore()).toBeNull();
      wait.resolve(true);
      await Promise.resolve();
      expect(apiSpy.streamChat).not.toHaveBeenCalled();
    });

    it('retryLast waits for the chat files the same way (useFilesGate)', async () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hello');
      pending[0]!.subject.next({
        type: 'error',
        source: 'fatal',
        code: 'stream_failed',
        message: 'boom',
      });
      const wait = deferred();
      svc.useFilesGate(() => wait.gate);
      svc.retryLast();
      expect(svc.waitingForFiles()).toBe(true);
      expect(apiSpy.streamChat).toHaveBeenCalledTimes(1);
      wait.resolve(true);
      await Promise.resolve();
      expect(apiSpy.streamChat).toHaveBeenCalledTimes(2);
    });

    it('a file that failed puts the question back in the composer', async () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      const wait = deferred();
      svc.submit('  hello  ', 'answer', wait.gate);
      wait.resolve(false);
      await Promise.resolve();
      expect(apiSpy.streamChat).not.toHaveBeenCalled();
      expect(svc.messages()).toEqual([]);
      expect(svc.streaming()).toBe(false);
      expect(svc.loading()).toBe(false);
      expect(svc.composerRestore()?.value).toBe('hello');
    });

    it('startThread makes a thread and binds the empty chat to it without reloading', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      const thread = {
        id: 'thr-new',
        title: 'New chat',
        createdAt: 1,
        updatedAt: 1,
        messageCount: 0,
      };
      apiSpy.createThread.mockReturnValue(of({ thread }));
      const ids: string[] = [];
      svc.startThread().subscribe((id) => ids.push(id));
      // Titled in the user's language until the first question names it.
      expect(apiSpy.createThread).toHaveBeenCalledWith({ title: 'New chat' });
      expect(ids).toEqual(['thr-new']);
      expect(svc.threadId()).toBe('thr-new');
      expect(threadsStub.adoptThread).toHaveBeenCalledWith(thread);
      expect(threadsStub.loadDetail).not.toHaveBeenCalled();
    });

    it('startThread titles the thread in Dutch for a Dutch user', () => {
      TestBed.inject(LanguageService).set('nl');
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      apiSpy.createThread.mockReturnValue(
        of({
          thread: {
            id: 'thr-nl',
            title: 'Nieuwe chat',
            createdAt: 1,
            updatedAt: 1,
            messageCount: 0,
          },
        }),
      );
      svc.startThread().subscribe();
      expect(apiSpy.createThread).toHaveBeenCalledWith({ title: 'Nieuwe chat' });
      localStorage.removeItem(LANG_STORAGE_KEY);
    });

    it('startThread refuses, with ChatNotReadyError, while a chosen thread is not on screen', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      // A thread was chosen whose history did not load: a new thread would replace it.
      activeId = 'thr-unloaded';
      const failed = vi.fn();
      svc.startThread().subscribe({ error: failed });
      expect(failed.mock.calls[0]![0]).toBeInstanceOf(ChatNotReadyError);
      expect(apiSpy.createThread).not.toHaveBeenCalled();
    });

    it('startThread deletes the thread again when the chat was replaced meanwhile', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      const answer = new Subject<{ thread: Thread }>();
      apiSpy.createThread.mockReturnValue(answer.asObservable());
      apiSpy.deleteThread.mockReturnValue(of<void>(undefined));
      const failed = vi.fn();
      svc.startThread().subscribe({ error: failed });
      svc.clearForNewChat();
      answer.next({
        thread: { id: 'thr-late', title: 'New chat', createdAt: 1, updatedAt: 1, messageCount: 0 },
      });
      expect(failed).toHaveBeenCalled();
      expect(apiSpy.deleteThread).toHaveBeenCalledWith('thr-late');
      expect(threadsStub.adoptThread).not.toHaveBeenCalled();
      expect(svc.threadId()).toBeNull();
    });

    it('binds threadId to the thread a done event names', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hello');
      pending[0]!.subject.next({
        type: 'done',
        citations: [],
        snippets: [],
        thread: { threadId: 'thr-9', messageId: 'm-1' },
        meta: { requestId: 'r1', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
      });
      expect(svc.threadId()).toBe('thr-9');
    });
  });

  describe('error states', () => {
    it('emits an agent-skipped state for non-fatal per-agent errors', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hi');
      pending[0]!.subject.next(agentError('jira', 'jira boom'));
      const state = svc.errorState();
      expect(state).not.toBeNull();
      expect(state!.kind).toBe('agent-skipped');
      expect(state!.source).toBe('jira');
      expect(state!.text).toEqual({ key: 'errors.chat.agentSkipped' });
      expect(svc.streaming()).toBe(true);
      expect(svc.nonFatalAgents().has('jira')).toBe(true);
    });

    it('emits an all-agents-failed state when all agents skip and answer is empty', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hi');
      const subj = pending[0]!.subject;
      subj.next(agentError('confluence', 'down'));
      subj.next(agentError('jira', 'down'));
      subj.next(agentError('filesystem', 'down'));
      subj.next({
        type: 'done',
        citations: [],
        snippets: [],
        meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 1 },
      });
      subj.complete();
      expect(svc.errorState()!.kind).toBe('all-agents-failed');
    });

    it("leaves the gateway's no_sources_reached to the no_results answer", () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hi');
      const subj = pending[0]!.subject;
      subj.next(NO_SOURCES_REACHED);
      subj.next({ type: 'token', text: 'No relevant information was found.' });
      subj.next({
        type: 'done',
        citations: [],
        snippets: [],
        meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 0 },
        answerCode: 'no_results',
      });
      subj.complete();

      expect(svc.errorState()).toBeNull();
      expect(svc.nonFatalAgents().size).toBe(0);
      expect(svc.messages()[1]).toEqual(
        expect.objectContaining({
          content: 'No relevant information was found.',
          answerCode: 'no_results',
          streaming: false,
        }),
      );
    });

    it('still tracks a skipped agent next to the gateway notice', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hi');
      pending[0]!.subject.next(agentError('jira', 'jira boom'));
      pending[0]!.subject.next(NO_SOURCES_REACHED);

      expect([...svc.nonFatalAgents()]).toEqual(['jira']);
      expect(svc.errorState()).toEqual(
        expect.objectContaining({ kind: 'agent-skipped', source: 'jira', detail: 'jira boom' }),
      );
    });

    it('emits a fusion-unavailable state for source: "fusion"', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hi');
      pending[0]!.subject.next({
        type: 'error',
        source: 'fusion',
        code: 'fusion_unavailable',
        message: 'fusion died',
      });
      expect(svc.errorState()!.kind).toBe('fusion-unavailable');
      expect(svc.streaming()).toBe(false);
      // One error block only: the inline one, not also an error bubble (#272).
      expect(svc.messages().map((m) => m.role)).toEqual(['user']);
    });

    it('clearError() resets errorState and skipped-agents', () => {
      const svc = TestBed.inject(ChatService);
      capsSubject.next({});
      svc.submit('hi');
      pending[0]!.subject.next(agentError('jira', 'jira boom'));
      svc.clearError();
      expect(svc.errorState()).toBeNull();
      expect(svc.nonFatalAgents().size).toBe(0);
    });

    describe('the error block belongs to its conversation (#389)', () => {
      function history(...rows: [role: 'user' | 'assistant' | 'error', content: string][]) {
        return of({
          thread: { id: 't1', title: 't1', createdAt: 0, updatedAt: 0, messageCount: rows.length },
          messages: rows.map(([role, content], i) => ({
            id: `m${i}`,
            threadId: 't1',
            role,
            content,
            createdAt: i + 1,
            ...(role === 'assistant' ? { snippets: [SNIPPET] } : {}),
          })),
        });
      }

      const SNIPPET = {
        id: 'conf-1',
        source: 'confluence' as const,
        title: 'Page',
        url: 'https://wiki.example.test/1',
        score: 0.9,
        text: 'text',
        metadata: {},
      };

      function fail(svc: ChatService): void {
        svc.submit('hi');
        pending[0]!.subject.next({
          type: 'error',
          source: 'fatal',
          code: 'stream_failed',
          message: 'gateway exploded',
        });
      }

      it('a new chat takes the fatal block of the chat before it away', () => {
        const svc = TestBed.inject(ChatService);
        capsSubject.next({});
        fail(svc);
        expect(svc.errorState()?.kind).toBe('fatal');

        svc.clearForNewChat();

        expect(svc.errorState()).toBeNull();
        expect(svc.error()).toBeNull();
        expect(svc.messages()).toEqual([]);
      });

      it('a new chat takes the skipped sources of the chat before it away', () => {
        const svc = TestBed.inject(ChatService);
        capsSubject.next({});
        svc.submit('hi');
        pending[0]!.subject.next(agentError('jira', 'jira boom'));
        expect(svc.nonFatalAgents().size).toBe(1);

        svc.clearForNewChat();

        expect(svc.errorState()).toBeNull();
        expect(svc.nonFatalAgents().size).toBe(0);
      });

      it('another thread takes the fatal block away, and shows its own answer', () => {
        const svc = TestBed.inject(ChatService);
        capsSubject.next({});
        fail(svc);
        threadsStub.loadDetail.mockReturnValue(history(['user', 'q'], ['assistant', 'Yes.']));

        svc.loadThread('t1');

        expect(svc.errorState()).toBeNull();
        expect(svc.messages().map((m) => m.content)).toEqual(['q', 'Yes.']);
      });

      it('shows no block for a question without an answer: stopped, or still answering', () => {
        // A stop before the first token stores nothing, an answer still streaming in another
        // tab or not stored yet looks the same: only a recorded failure is a failure.
        threadsStub.loadDetail.mockReturnValue(
          history(['user', 'q1'], ['assistant', 'Yes.'], ['user', 'q2']),
        );
        const svc = TestBed.inject(ChatService);

        svc.loadThread('t1');

        expect(svc.messages().map((m) => m.content)).toEqual(['q1', 'Yes.', 'q2']);
        expect(svc.errorState()).toBeNull();
      });

      it('shows the generic block for a recorded stream_failed', () => {
        threadsStub.loadDetail.mockReturnValue(history(['user', 'q'], ['error', 'stream_failed']));
        const svc = TestBed.inject(ChatService);

        svc.loadThread('t1');

        expect(svc.messages().map((m) => m.role)).toEqual(['user']);
        expect(svc.errorState()).toEqual({
          kind: 'fatal',
          text: { key: 'errors.stream.stream_failed' },
          detail: '',
        });
      });

      it.each(['fusion_unavailable', 'fusion_error'])(
        'shows the fusion block for a recorded %s, as the live failure does',
        (code) => {
          threadsStub.loadDetail.mockReturnValue(history(['user', 'q'], ['error', code]));
          const svc = TestBed.inject(ChatService);

          svc.loadThread('t1');

          expect(svc.messages().map((m) => m.role)).toEqual(['user']);
          expect(svc.errorState()).toEqual({
            kind: 'fusion-unavailable',
            text: { key: 'errors.stream.fusion_unavailable' },
            detail: '',
          });
        },
      );

      it.each(['fusion_context_overflow', 'fusion_busy', 'calculation_time_limit'])(
        'shows the text of a recorded %s in the fatal block',
        (code) => {
          threadsStub.loadDetail.mockReturnValue(history(['user', 'q'], ['error', code]));
          const svc = TestBed.inject(ChatService);

          svc.loadThread('t1');

          expect(svc.errorState()).toEqual({
            kind: 'fatal',
            text: { key: `errors.stream.${code}` },
            detail: '',
          });
        },
      );

      it('shows the generic block for an unknown code or the free text of an older gateway', () => {
        const svc = TestBed.inject(ChatService);
        for (const content of ['some_future_code', 'Something went wrong', 'no_sources_reached']) {
          threadsStub.loadDetail.mockReturnValue(history(['user', 'q'], ['error', content]));
          svc.loadThread('t1');
          expect(svc.errorState()).toEqual({
            kind: 'fatal',
            text: { key: 'errors.stream.stream_failed' },
            detail: '',
          });
        }
      });

      it('shows an answer that was stored empty as that block, not as an empty answer', () => {
        threadsStub.loadDetail.mockReturnValue(
          history(['user', 'q1'], ['assistant', 'Yes.'], ['user', 'q2'], ['assistant', '  ']),
        );
        const svc = TestBed.inject(ChatService);

        svc.loadThread('t1');

        expect(svc.messages().map((m) => m.content)).toEqual(['q1', 'Yes.', 'q2']);
        expect(svc.errorState()?.kind).toBe('fatal');
      });

      it('shows no block for a complete thread, and none for an empty one', () => {
        const svc = TestBed.inject(ChatService);
        threadsStub.loadDetail.mockReturnValue(history(['user', 'q'], ['assistant', 'Yes.']));
        svc.loadThread('t1');
        expect(svc.errorState()).toBeNull();

        threadsStub.loadDetail.mockReturnValue(history());
        svc.loadThread('t1');
        expect(svc.messages()).toEqual([]);
        expect(svc.errorState()).toBeNull();
      });

      it('leaves out a stored message of the old error role', () => {
        threadsStub.loadDetail.mockReturnValue(
          history(['user', 'q'], ['error', 'Something went wrong'], ['assistant', 'Yes.']),
        );
        const svc = TestBed.inject(ChatService);

        svc.loadThread('t1');

        expect(svc.messages().map((m) => m.content)).toEqual(['q', 'Yes.']);
        expect(svc.errorState()).toBeNull();
      });

      it.each(['stream_failed', 'fusion_busy'])(
        'Retry on a reloaded %s asks again in the same thread',
        (code) => {
          activeId = 't1';
          threadsStub.loadDetail.mockReturnValue(history(['user', 'q'], ['error', code]));
          const svc = TestBed.inject(ChatService);
          capsSubject.next({});
          svc.loadThread('t1');
          expect(svc.errorState()?.kind).toBe('fatal');

          svc.retryLast();

          expect(apiSpy.streamChat).toHaveBeenCalledTimes(1);
          expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({ question: 'q', threadId: 't1' });
          expect(svc.errorState()).toBeNull();
        },
      );

      it.each<[string, StoredAsk | undefined, Partial<AskRequest>]>([
        [
          'a calculation in its project',
          { mode: 'calculate', projectId: 'project-1' },
          { mode: 'calculate', projectId: 'project-1', language: 'en' },
        ],
        [
          'picked sources',
          { picks: ['jira', 'conversation'] },
          { picks: ['jira', 'conversation'] },
        ],
        ['an ordinary question', undefined, {}],
      ])('Retry after a reload repeats %s, whatever is chosen now', (_name, ask, expected) => {
        activeId = 't1';
        const thread = { id: 't1', title: 't1', createdAt: 0, updatedAt: 0, messageCount: 2 };
        const stored = { threadId: 't1', createdAt: 0, citations: [], snippets: [] };
        threadsStub.loadDetail.mockReturnValue(
          of({
            thread,
            messages: [
              { ...stored, id: 'm1', role: 'user', content: 'q', ...(ask ? { ask } : {}) },
              { ...stored, id: 'm2', role: 'error', content: 'stream_failed' },
            ],
          } as ThreadDetailResponse),
        );
        const svc = TestBed.inject(ChatService);
        capsSubject.next({
          projects: { available: true, maxFileSizeMb: 1, allowedExtensions: [], calculate: true },
        });
        svc.selectProject('another-project');
        svc.loadThread('t1');

        svc.retryLast();

        expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({
          question: 'q',
          threadId: 't1',
          ...expected,
        });
        // A second retry repeats the same thing.
        pending[0]!.subject.error(new StreamHttpError(500, null));
        svc.retryLast();
        expect(apiSpy.streamChat.mock.lastCall![0]).toMatchObject(expected);
      });

      it('Retry after a failure in a new chat stays in the thread the gateway made', () => {
        const svc = TestBed.inject(ChatService);
        capsSubject.next({});
        svc.submit('hi');
        activeId = null;
        threadsStub.onChatDoneWithThread.mockImplementation((id: string) => {
          activeId = id;
        });
        pending[0]!.subject.next({
          type: 'error',
          source: 'fusion',
          code: 'fusion_unavailable',
          message: 'fusion died',
          threadId: 't9',
        });
        expect(svc.errorState()?.kind).toBe('fusion-unavailable');

        svc.retryLast();

        expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({ question: 'hi', threadId: 't9' });
      });
    });
  });

  describe('picked sources (#480)', () => {
    const refusal = (status: number, body: object) =>
      apiSpy.streamChat.mockReturnValueOnce(throwError(() => new StreamHttpError(status, body)));

    it('sends the picks, and no field without any', () => {
      const svc = TestBed.inject(ChatService);
      svc.submit('q', 'answer', undefined, ['jira']);
      expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({ question: 'q', picks: ['jira'] });
      expect(svc.messages()[0]!.ask).toEqual({ picks: ['jira'] });
      svc.submit('q', 'answer', undefined, []);
      expect(apiSpy.streamChat.mock.lastCall![0]).toEqual({ question: 'q' });
      expect(svc.messages().at(-2)!.ask).toBeUndefined();
    });

    it.each([
      [409, { code: 'source_pick_unavailable', field: 'picks' }],
      [400, { code: 'invalid_request', field: 'picks' }],
    ])('takes back a question whose pick is refused (%i), with its picks', (status, body) => {
      const svc = TestBed.inject(ChatService);
      refusal(status, body);
      svc.submit('q', 'answer', undefined, ['conversation']);
      expect(svc.messages()).toEqual([]);
      expect(svc.streaming()).toBe(false);
      expect(svc.errorState()).toBeNull();
      expect(svc.accessNotice()?.text).toEqual({ key: 'errors.api.source_pick_unavailable' });
      expect(svc.composerRestore()).toMatchObject({ value: 'q', picks: ['conversation'] });
      expect(apiSpy.streamChat).toHaveBeenCalledTimes(1);
    });

    it('sends only the question and its picks in an incognito chat', () => {
      const streamIncognitoChat = vi.fn(() => new Subject<StreamEvent>());
      Object.assign(apiSpy, { streamIncognitoChat });
      Object.assign(threadsStub, { selectThread: vi.fn() });
      const svc = TestBed.inject(ChatService);
      svc.enterIncognito('s1', () => undefined);
      svc.submit('q', 'answer', undefined, ['conversation']);
      expect(streamIncognitoChat).toHaveBeenCalledWith(
        's1',
        { question: 'q', picks: ['conversation'] },
        expect.anything(),
      );
      expect(apiSpy.streamChat).not.toHaveBeenCalled();
    });

    it('shows any other failure of such a question as before', () => {
      const svc = TestBed.inject(ChatService);
      refusal(400, { code: 'invalid_request', field: 'question' });
      svc.submit('q', 'answer', undefined, ['jira']);
      expect(svc.errorState()?.kind).toBe('fatal');
      expect(svc.accessNotice()).toBeNull();
    });

    it('a retry waits for the files of the chat only when it searches them', () => {
      const svc = TestBed.inject(ChatService);
      const gate = vi.fn(() => new Promise<boolean>(() => undefined));
      svc.useFilesGate(() => gate);
      svc.submit('q', 'answer', undefined, ['jira']);
      pending[0]!.subject.error(new StreamHttpError(500, null));
      svc.retryLast();
      expect(gate).not.toHaveBeenCalled();
      expect(apiSpy.streamChat).toHaveBeenCalledTimes(2);
      svc.submit('q', 'answer', undefined, ['conversation']);
      pending[2]!.subject.error(new StreamHttpError(500, null));
      svc.retryLast();
      expect(gate).toHaveBeenCalledTimes(1);
    });
  });

  it('keeps the filters (#479) and the missing sources (#537) with the answer', () => {
    const questionFilters = [
      { source: 'filesystem', applied: true, dateFrom: null, dateTo: null, fileTypes: ['pdf'] },
    ];
    const svc = TestBed.inject(ChatService);
    svc.submit('q');
    pending[0]!.subject.next({
      type: 'done',
      citations: [],
      snippets: [],
      meta: { requestId: 'r', durationMs: 1, agentLatencies: {}, fusionLatencyMs: 0 },
      questionFilters,
      missingSources: ['jira'],
    });
    expect(svc.messages().at(-1)!.questionFilters).toEqual(questionFilters);
    expect(svc.messages().at(-1)!.missingSources).toEqual(['jira']);
  });

  it('keeps the synchronous ask() path available for tooling', () => {
    // Sanity check: ChatService never calls api.ask() now, but the spy is
    // still wired up via the readiness contract on ApiService.
    apiSpy.ask.mockReturnValue(
      of({
        answer: '',
        citations: [],
        snippets: [],
        meta: { requestId: '', durationMs: 0, agentLatencies: {}, fusionLatencyMs: 0 },
      }),
    );
    const svc = TestBed.inject(ChatService);
    capsSubject.next({});
    svc.submit('hi');
    expect(apiSpy.ask).not.toHaveBeenCalled();
    expect(apiSpy.streamChat).toHaveBeenCalled();
  });
});
