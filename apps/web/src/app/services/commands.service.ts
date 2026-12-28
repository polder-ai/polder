/**
 * The `@` sources and `/` actions of the chat box for this user (`GET /api/commands`, #480,
 * ADR 0030). Part of the command bar's lazy chunk: import it from there only, so the chat page's
 * own chunk stays small.
 *
 * Nothing loads until the chat box needs it (`refresh`, `settled`), because the gateway asks every
 * service for its health to answer. The list says what a user can use now, so one older than
 * COMMANDS_STALE_MS loads again when the menu opens; the known list stays on screen meanwhile,
 * and also when that load fails. Another user, another access, or a policy 403 forgets it.
 *
 *   - `failed`: the list could not be loaded, so nobody knows whether `@name` is a source;
 *   - `absent`: the gateway has no such route (404, an older version). It would ignore a pick
 *     and search everything, so the web app then never sends one.
 */

import { HttpErrorResponse } from '@angular/common/http';
import { Service, effect, inject, signal, untracked } from '@angular/core';
import { type CommandInfo, type CommandsResponse, COMMAND_KINDS } from '@polder-ai/shared-types';
import { catchError, firstValueFrom, map, of } from 'rxjs';

import { AVAILABLE_LANGS } from '../i18n/i18n.config';
import { CURRENT_ACCESS, onAccessDenied } from './access.util';
import { ApiService } from './api.service';
import { CURRENT_USER_ID } from './identity.service';

/** A list older than this loads again when the menu opens. */
export const COMMANDS_STALE_MS = 15_000;

export interface CommandsState {
  status: 'idle' | 'loading' | 'ready' | 'failed' | 'absent';
  /** Empty unless `ready`. */
  commands: readonly CommandInfo[];
}

const IDLE: CommandsState = { status: 'idle', commands: [] };

@Service()
export class CommandsService {
  private readonly api = inject(ApiService);
  private readonly access = inject(CURRENT_ACCESS);
  private readonly userId = inject(CURRENT_USER_ID);

  private readonly _state = signal<CommandsState>(IDLE);
  readonly state = this._state.asReadonly();

  private inFlight: Promise<CommandsState> | null = null;
  private loadedAt = 0;
  /** Counts what the list belongs to: an answer for a previous user or access is dropped. */
  private generation = 0;

  constructor() {
    let audience = untracked(() => this.audience());
    effect(() => {
      const now = this.audience();
      if (now !== audience) {
        audience = now;
        untracked(() => this.forget());
      }
    });
    onAccessDenied(() => this.forget());
  }

  /** Loads the list unless a fresh one is there; for the menu. */
  refresh(): void {
    if (this._state().status !== 'ready' || Date.now() - this.loadedAt > COMMANDS_STALE_MS) {
      void this.load();
    }
  }

  /** The known list, or the outcome of loading it; for a question that is being sent. */
  async settled(): Promise<CommandsState> {
    const state = this._state();
    return state.status === 'ready' ? state : this.load();
  }

  private load(): Promise<CommandsState> {
    if (this.inFlight) {
      return this.inFlight;
    }
    const generation = this.generation;
    if (this._state().status !== 'ready') {
      this._state.set({ status: 'loading', commands: [] });
    }
    const call = firstValueFrom(
      this.api.getCommands().pipe(
        map((res): CommandsState => ({ status: 'ready', commands: commandsOf(res) })),
        catchError((err: unknown) => of(this.failure(err))),
      ),
    ).then((outcome) => {
      if (generation !== this.generation) {
        // Forgotten meanwhile: ask again for the user and access of now.
        return this.load();
      }
      this.inFlight = null;
      if (outcome.status === 'ready') {
        this.loadedAt = Date.now();
      } else if (outcome.status === 'failed' && this._state().status === 'ready') {
        return this._state();
      }
      this._state.set(outcome);
      return outcome;
    });
    this.inFlight = call;
    return call;
  }

  private failure(err: unknown): CommandsState {
    if (err instanceof HttpErrorResponse && err.status === 404) {
      return { status: 'absent', commands: [] };
    }
    console.warn('[commands] call failed, the menu stays closed until it loads');
    return { status: 'failed', commands: [] };
  }

  private forget(): void {
    this.generation += 1;
    this.inFlight = null;
    this._state.set(IDLE);
  }

  private audience(): string {
    const access = this.access();
    return JSON.stringify([
      this.userId(),
      access && [access.basis, access.roles.map((r) => r.id), access.sources, access.features],
    ]);
  }
}

/** The usable commands of an answer; anything malformed is left out. A body without a list throws. */
function commandsOf(res: CommandsResponse): CommandInfo[] {
  return res.commands.filter(isCommand);
}

function isCommand(value: unknown): value is CommandInfo {
  if (typeof value !== 'object' || value === null) {
    return false;
  }
  const c = value as Partial<CommandInfo>;
  return (
    typeof c.id === 'string' &&
    (COMMAND_KINDS as readonly unknown[]).includes(c.kind) &&
    AVAILABLE_LANGS.every(
      (lang) =>
        typeof c.names?.[lang] === 'string' &&
        Array.isArray(c.aliases?.[lang]) &&
        typeof c.description?.[lang] === 'string' &&
        typeof c.example?.[lang] === 'string',
    )
  );
}
