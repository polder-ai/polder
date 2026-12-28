/** Loading the chat box's commands: when, for whom, and what a failure means. */

import { HttpErrorResponse } from '@angular/common/http';
import { TestBed } from '@angular/core/testing';
import type { CommandsResponse } from '@polder-ai/shared-types';
import { type Observable, Subject, of, throwError } from 'rxjs';

import { CURRENT_ACCESS } from './access.util';
import { ApiService } from './api.service';
import { COMMANDS_STALE_MS, CommandsService } from './commands.service';

const JIRA = {
  id: 'jira',
  kind: 'source',
  names: { en: 'jira', nl: 'jira' },
  aliases: { en: [], nl: [] },
  description: { en: 'd', nl: 'd' },
  example: { en: 'e', nl: 'e' },
  available: true,
} as const;
const ANSWER = { commands: [JIRA] } as unknown as CommandsResponse;

describe('CommandsService', () => {
  const getCommands = vi.fn<() => Observable<CommandsResponse>>();

  function service(): CommandsService {
    TestBed.configureTestingModule({
      providers: [{ provide: ApiService, useValue: { getCommands } }],
    });
    return TestBed.inject(CommandsService);
  }

  beforeEach(() => {
    getCommands.mockReset().mockReturnValue(of(ANSWER));
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('asks nothing until it is needed, and shares one call', async () => {
    const pending = new Subject<CommandsResponse>();
    getCommands.mockReturnValue(pending);
    const svc = service();
    expect(getCommands).not.toHaveBeenCalled();
    svc.refresh();
    const settled = svc.settled();
    expect(svc.state().status).toBe('loading');
    pending.next(ANSWER);
    pending.complete();
    expect(await settled).toEqual({ status: 'ready', commands: [JIRA] });
    expect(getCommands).toHaveBeenCalledTimes(1);
  });

  it('loads an old list again and keeps it when that fails', async () => {
    vi.useFakeTimers();
    const svc = service();
    await svc.settled();
    svc.refresh();
    expect(getCommands).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(COMMANDS_STALE_MS + 1);
    getCommands.mockReturnValue(throwError(() => new HttpErrorResponse({ status: 503 })));
    svc.refresh();
    expect(getCommands).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(0);
    expect(svc.state()).toEqual({ status: 'ready', commands: [JIRA] });
  });

  it('tells a gateway without commands (404) from a list that did not load', async () => {
    const svc = service();
    getCommands.mockReturnValue(throwError(() => new HttpErrorResponse({ status: 500 })));
    expect((await svc.settled()).status).toBe('failed');
    getCommands.mockReturnValue(throwError(() => new HttpErrorResponse({ status: 404 })));
    expect((await svc.settled()).status).toBe('absent');
    getCommands.mockReturnValue(of(ANSWER));
    expect((await svc.settled()).status).toBe('ready');
  });

  it('leaves malformed entries out, and fails on an answer without a list', async () => {
    const svc = service();
    getCommands.mockReturnValue(
      of({ commands: [JIRA, { id: 'x' }, null] } as unknown as CommandsResponse),
    );
    expect((await svc.settled()).commands).toEqual([JIRA]);
    TestBed.resetTestingModule();
    getCommands.mockReturnValue(of({} as CommandsResponse));
    expect((await service().settled()).status).toBe('failed');
  });

  it('forgets the list when the access changes, also an answer still on its way', async () => {
    const svc = service();
    const first = new Subject<CommandsResponse>();
    getCommands.mockReturnValueOnce(first);
    const settled = svc.settled();
    TestBed.inject(CURRENT_ACCESS).set({ basis: 'roles', roles: [], sources: [] } as never);
    TestBed.tick();
    expect(svc.state().status).toBe('idle');
    first.next({ commands: [] });
    first.complete();
    expect((await settled).commands).toEqual([JIRA]);
    expect(getCommands).toHaveBeenCalledTimes(2);
  });
});
