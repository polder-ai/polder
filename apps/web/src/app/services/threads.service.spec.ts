/**
 * Unit tests for `ThreadsService`.
 *
 * Mocks {@link ApiService} with Vitest mocks and exercises the signal store
 * across list/create/rename/delete and the chat-done auto-refresh path; a
 * refresh that fails keeps the list it had (plain stubs).
 */

import { HttpErrorResponse } from '@angular/common/http';
import { TestBed } from '@angular/core/testing';
import { Observable, Subject, firstValueFrom, of, throwError } from 'rxjs';
import type { Mocked } from 'vitest';
import type {
  CreateThreadResponse,
  ListThreadsResponse,
  Thread,
  ThreadDetailResponse,
} from '@polder-ai/shared-types';

import { ApiService } from './api.service';
import { ThreadsService } from './threads.service';

function thread(id: string, title: string, updatedAt = 0): Thread {
  return { id, title, createdAt: 0, updatedAt, messageCount: 0 };
}

describe('ThreadsService', () => {
  let apiSpy: Mocked<
    Pick<ApiService, 'listThreads' | 'getThread' | 'createThread' | 'renameThread' | 'deleteThread'>
  >;

  beforeEach(() => {
    apiSpy = {
      listThreads: vi.fn(),
      getThread: vi.fn(),
      createThread: vi.fn(),
      renameThread: vi.fn(),
      deleteThread: vi.fn(),
    };
    TestBed.configureTestingModule({
      providers: [ThreadsService, { provide: ApiService, useValue: apiSpy }],
    });
  });

  it('loads threads sorted by updatedAt desc', () => {
    apiSpy.listThreads.mockReturnValue(
      of<ListThreadsResponse>({
        threads: [thread('a', 'A', 100), thread('b', 'B', 300), thread('c', 'C', 200)],
      }),
    );
    const svc = TestBed.inject(ThreadsService);
    svc.loadThreads();
    const ids = svc.threads().map((t) => t.id);
    expect(ids).toEqual(['b', 'c', 'a']);
    expect(svc.loading()).toBe(false);
  });

  it('selectThread updates activeThreadId', () => {
    apiSpy.listThreads.mockReturnValue(of({ threads: [] }));
    const svc = TestBed.inject(ThreadsService);
    svc.selectThread('thr-9');
    expect(svc.activeThreadId()).toBe('thr-9');
    svc.selectThread(null);
    expect(svc.activeThreadId()).toBeNull();
  });

  it('createThread inserts new thread + selects it', () => {
    apiSpy.listThreads.mockReturnValue(of({ threads: [] }));
    apiSpy.createThread.mockReturnValue(
      of<CreateThreadResponse>({ thread: thread('new', 'New', 999) }),
    );
    const svc = TestBed.inject(ThreadsService);
    svc.createThread('New').subscribe();
    expect(svc.threads().some((t) => t.id === 'new')).toBe(true);
    expect(svc.activeThreadId()).toBe('new');
  });

  it('adoptThread puts a thread made elsewhere on top and selects it, without a call (#413)', () => {
    apiSpy.listThreads.mockReturnValue(of({ threads: [] }));
    const svc = TestBed.inject(ThreadsService);
    svc.adoptThread(thread('made', 'New chat', 5));
    expect(svc.threads().map((t) => t.id)).toEqual(['made']);
    expect(svc.activeThreadId()).toBe('made');
    expect(apiSpy.createThread).not.toHaveBeenCalled();
  });

  it('renameThread is optimistic and rolls back on failure', () => {
    apiSpy.listThreads.mockReturnValue(of({ threads: [thread('a', 'Old', 1)] }));
    const svc = TestBed.inject(ThreadsService);
    svc.loadThreads();

    apiSpy.renameThread.mockReturnValue(throwError(() => new Error('boom')));
    svc.renameThread('a', 'Better').subscribe({ error: () => undefined });
    // Rollback already applied: title is back to "Old".
    expect(svc.threads().find((t) => t.id === 'a')!.title).toBe('Old');
  });

  it('deleteThread removes the row optimistically', () => {
    apiSpy.listThreads.mockReturnValue(of({ threads: [thread('a', 'A'), thread('b', 'B')] }));
    apiSpy.deleteThread.mockReturnValue(of(void 0));
    const svc = TestBed.inject(ThreadsService);
    svc.loadThreads();
    svc.selectThread('a');

    svc.deleteThread('a').subscribe();
    expect(svc.threads().some((t) => t.id === 'a')).toBe(false);
    expect(svc.activeThreadId()).toBeNull();
  });

  describe('a delete that fails (#413: the chat has files and the agent is down)', () => {
    function failWith(status: number, code: string): void {
      apiSpy.deleteThread.mockReturnValue(
        throwError(() => new HttpErrorResponse({ status, error: { code, message: 'x' } })),
      );
    }

    it.each([
      [503, 'project_agent_unavailable'],
      [502, 'project_agent_error'],
    ])('keeps the chat on screen and says its files could not go (%s %s)', (status, code) => {
      apiSpy.listThreads.mockReturnValue(of({ threads: [thread('a', 'A'), thread('b', 'B')] }));
      failWith(status, code);
      const svc = TestBed.inject(ThreadsService);
      svc.loadThreads();
      svc.selectThread('a');

      svc.deleteThread('a').subscribe({ error: () => undefined });
      expect(svc.activeThreadId()).toBe('a');
      expect(
        svc
          .threads()
          .map((t) => t.id)
          .sort(),
      ).toEqual(['a', 'b']);
      expect(svc.deleteNotice()).toEqual({ key: 'chat.sidebar.deleteFilesFailed' });
      svc.dismissDeleteNotice();
      expect(svc.deleteNotice()).toBeNull();
    });

    it('says the chat could not be deleted for any other failure', () => {
      apiSpy.listThreads.mockReturnValue(of({ threads: [thread('a', 'A')] }));
      failWith(500, 'internal_error');
      const svc = TestBed.inject(ThreadsService);
      svc.loadThreads();
      svc.selectThread('a');
      svc.deleteThread('a').subscribe({ error: () => undefined });
      expect(svc.activeThreadId()).toBe('a');
      expect(svc.deleteNotice()).toEqual({ key: 'chat.sidebar.deleteFailed' });
    });

    it('lets the active thread go only once the delete succeeded', () => {
      apiSpy.listThreads.mockReturnValue(of({ threads: [thread('a', 'A')] }));
      const answer = new Subject<void>();
      apiSpy.deleteThread.mockReturnValue(answer.asObservable());
      const svc = TestBed.inject(ThreadsService);
      svc.loadThreads();
      svc.selectThread('a');
      svc.deleteThread('a').subscribe();
      expect(svc.threads()).toEqual([]);
      expect(svc.activeThreadId()).toBe('a');
      answer.next();
      answer.complete();
      expect(svc.activeThreadId()).toBeNull();
      expect(svc.deleteNotice()).toBeNull();
    });
  });

  it('onChatDoneWithThread refreshes the list and selects the thread', () => {
    const subject = new Subject<ListThreadsResponse>();
    apiSpy.listThreads.mockReturnValue(
      new Observable<ListThreadsResponse>((sub) => subject.subscribe(sub)),
    );
    const svc = TestBed.inject(ThreadsService);
    svc.onChatDoneWithThread('xyz');
    expect(svc.activeThreadId()).toBe('xyz');
    // listThreads got called by refresh().
    expect(apiSpy.listThreads).toHaveBeenCalled();
    subject.next({ threads: [thread('xyz', 'fresh', 5)] });
    expect(svc.threads().some((t) => t.id === 'xyz')).toBe(true);
  });

  it('loadDetail returns the persisted messages and updates the cache', async () => {
    apiSpy.listThreads.mockReturnValue(of({ threads: [] }));
    apiSpy.getThread.mockReturnValue(
      of<ThreadDetailResponse>({
        thread: thread('a', 'A', 555),
        messages: [
          {
            id: 'm1',
            threadId: 'a',
            role: 'user',
            content: 'hi',
            createdAt: 1,
          },
        ],
      }),
    );
    const svc = TestBed.inject(ThreadsService);
    const res = await firstValueFrom(svc.loadDetail('a'));
    expect(res.messages.length).toBe(1);
    expect(svc.threads().some((t) => t.id === 'a')).toBe(true);
  });

  it('loadThreads keeps an empty list when the BE call errors', () => {
    apiSpy.listThreads.mockReturnValue(throwError(() => new Error('down')));
    const svc = TestBed.inject(ThreadsService);
    svc.loadThreads();
    expect(svc.threads()).toEqual([]);
    expect(svc.error()).toBe('down');
  });
});

/**
 * A list load that fails after one succeeded (the gateway throttles the
 * refresh after an answer, or is briefly down) keeps the list on screen.
 * Portable on purpose: a plain stub whose next answer the test sets, no
 * runner-specific spies.
 */
describe('ThreadsService when a refresh fails', () => {
  let answer: () => Observable<ListThreadsResponse>;

  beforeEach(() => {
    const api: Pick<ApiService, 'listThreads'> = { listThreads: () => answer() };
    TestBed.configureTestingModule({ providers: [{ provide: ApiService, useValue: api }] });
  });

  function loaded(): ThreadsService {
    answer = () => of({ threads: [thread('a', 'Leave', 2), thread('b', 'Sprint', 1)] });
    const svc = TestBed.inject(ThreadsService);
    svc.loadThreads();
    return svc;
  }

  it('keeps the list it loaded last and reports the failure', () => {
    const svc = loaded();

    answer = () =>
      throwError(
        () =>
          new HttpErrorResponse({
            status: 429,
            statusText: 'Too Many Requests',
            url: '/api/threads',
          }),
      );
    svc.onChatDoneWithThread('a');

    expect(svc.threads().map((t) => t.id)).toEqual(['a', 'b']);
    expect(svc.activeThreadId()).toBe('a');
    expect(svc.error()).toContain('429 Too Many Requests');
    expect(svc.loading()).toBe(false);
  });

  it('reports a failure without a message as the generic error text', () => {
    const svc = loaded();
    answer = () => throwError(() => null);
    svc.refresh();
    expect(svc.error()).toBe('Something went wrong. Try again.');
  });

  it('shows the next list that loads, and clears the failure', () => {
    const svc = loaded();
    answer = () => throwError(() => new Error('gateway down'));
    svc.refresh();
    expect(svc.error()).toBe('gateway down');

    answer = () => of({ threads: [thread('c', 'New', 3), thread('a', 'Leave', 2)] });
    svc.refresh();

    expect(svc.threads().map((t) => t.id)).toEqual(['c', 'a']);
    expect(svc.error()).toBeNull();
  });
});
