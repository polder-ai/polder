/**
 * Signal-based state container for the active chat session.
 *
 * Streams `/api/chat/stream` over SSE-via-fetch:
 *   - The user message is appended immediately, followed by an assistant
 *     placeholder with `streaming: true`; tokens land in its `content`.
 *   - `phase` tracks the latest StreamPhase from the gateway, driving the
 *     thinking indicator.
 *   - `cancel()` aborts the in-flight stream; the partial answer stays with
 *     `cancelled: true`.
 *   - `submit()` while streaming aborts and replaces: the previous stream is
 *     cancelled and the new question starts a fresh one. Nothing is queued.
 *   - A `done` event with `answerCode` marks a fixed gateway answer (for
 *     example `no_results`): the message shows the web app's own text.
 *   - A `done` event with `uncited` marks a model answer without a valid
 *     citation; a reloaded thread keeps the flag.
 *
 * Threads: the surface follows the active thread of {@link ThreadsService}.
 * A resource keyed on `activeThreadId` replaces the in-memory message list
 * with the persisted history of a thread (and cancels any in-flight stream),
 * or empties the surface when the active thread is cleared elsewhere.
 * `clearForNewChat()` resets the surface for a fresh question. A question
 * carries the active `threadId`; a `done` event with a `thread` payload, or
 * an `error` event with a `threadId` (the stream then ends without `done`),
 * makes that thread the active one and refreshes the list.
 *
 * Failures (#389): a failed answer is shown as the inline error block
 * (`errorState`), never as a message, and the block belongs to the conversation
 * it was shown for: a new chat or another thread clears it. The gateway stores
 * the question of a failed answer and a message with role `error` whose content
 * is the stream's error code, so a thread that is loaded and ends with that
 * message shows the block of that code (a code it does not know, or the free
 * text of an older gateway, shows the generic `fatal` block); an answer stored
 * empty is not shown and shows the generic block too. A question that ends the
 * thread without either was stopped or is still being answered (in another
 * tab, or its answer is not stored yet): no block. Retry asks the question
 * again in that thread.
 *
 * Roles and permissions, inert while the capabilities carry no `access`:
 *   - `askBlocked` explains why nothing can be asked (local chat not usable);
 *   - a policy 403 on a question (AccessDeniedError) takes the question and
 *     its placeholder back off the surface, shows `accessNotice` and puts the
 *     question back in the composer (`composerRestore`); the capabilities
 *     load again by themselves (ACCESS_DENIALS).
 *
 * Projects: with `selectProject(id)` the composer answers from one of the user's
 * projects. The question then carries `projectId` and never `sources` (the
 * gateway refuses both together); `selectProject(null)` goes back to the normal
 * sources. The choice only counts while the capabilities say projects are
 * available, and is dropped when the gateway no longer knows the project.
 *
 * Calculations (#319): `submit(question, 'calculate')` sends the question with
 * `mode: 'calculate'` (it needs the selected project; the gateway refuses it
 * without one) and the page language, which the calculation's texts and
 * numbers follow while no answer language is saved. `progress` holds the `{done, total}` of the latest
 * `calculation.reading` phase for the thinking indicator ("7 of 13 read").
 *
 * Picked sources (#480, ADR 0030): `submit` with `picks` searches exactly those. A pick the
 * gateway cannot search (an empty chat, a source that has gone) is refused before anything is
 * stored: the question leaves the surface and goes back into the composer with its picks, and
 * `accessNotice` says why. It is never asked again without the picks.
 *
 * Retry (#458): each question on the surface keeps the options it was asked with
 * (`ChatMessage.ask`, stored by the gateway), and `retryLast` asks with those, whatever the
 * composer says now. A project that has gone since then is an error, not a wider search.
 *
 * Incognito (#252, ADR 0020): between `enterIncognito(sid)` and `leaveIncognito()`
 * a question goes to the incognito session's own stream route with the question
 * and its picks only (no thread, project, sources or mode), so nothing is saved as a thread and
 * the thread list does not change. Nothing of such a conversation is written to
 * the console. When the gateway no longer knows the session, the `onEnded`
 * callback runs (the page then leaves the session and says it ended).
 *
 * Files of a chat (#413): `threadId` is the thread the conversation on screen
 * belongs to, and `surface` changes whenever another conversation replaces it
 * (a new chat, another thread, incognito). `startThread()` gives an empty chat
 * a thread before its first question, so a file has a chat to belong to. A
 * question can wait for the chat's files (`submit` with a SubmitGate): it is
 * shown at once with "Reading the file…" (`waitingForFiles`) and sent when the
 * files are ready. Stop, or a file that failed, takes the question off the
 * screen and puts it back in the composer; a new chat or another thread drops
 * it (the user went elsewhere). `retryLast` waits the same way, through the
 * gate the chat's files register (`useFilesGate`).
 *
 * Texts for the user are translation keys (I18nText, under `errors.*`);
 * `error` keeps the technical reason for logs and tests.
 */

import { Service, computed, inject, signal } from '@angular/core';
import { rxResource } from '@angular/core/rxjs-interop';
import { TranslocoService } from '@jsverse/transloco';
import type { Observable, Subscription } from 'rxjs';
import { catchError, finalize, map, of, tap, throwError } from 'rxjs';
import type {
  AccessDeniedCode,
  AskMode,
  AskRequest,
  ErrorEvent,
  MessageFeedback,
  SourcePick,
  StoredAsk,
  StreamErrorCode,
  StreamEvent,
  StreamPhase,
  ThreadDetailResponse,
  ThreadMessage,
} from '@polder-ai/shared-types';
import { STREAM_ERROR_CODES } from '@polder-ai/shared-types';

import { bodyCode, errorText, streamErrorText } from '../i18n/error-texts';
import { DEFAULT_LANG, isAppLang } from '../i18n/i18n.config';
import { type I18nText, i18nText } from '../i18n/i18n-text';
import type { ChatMessage, ChatMessageRole } from '../models/chat-message.model';
import {
  AGENT_REGISTRY,
  AccessDeniedError,
  CURRENT_ACCESS,
  accessDeniedText,
  askBlockedText,
} from './access.util';
import { ApiService, StreamHttpError } from './api.service';
import { CapabilitiesService } from './capabilities.service';
import { ThreadsService } from './threads.service';

/**
 * Text for the composer (same shape as the chat input's preset): `tick`
 * comes from {@link nextComposerTick}, so of several sources the newest wins.
 */
export interface ComposerText {
  tick: number;
  value: string;
  /** With `value`, the question's own picks and mode; absent leaves those of the composer. */
  picks?: readonly SourcePick[];
  mode?: AskMode;
}

/** The gateway's code for a pick it cannot search (409), and here for any refused pick. */
const PICK_REFUSED = 'source_pick_unavailable';

let composerTick = 0;

/** A composer tick no earlier text has used (ticks start at 1; 0 means "none yet"). */
export function nextComposerTick(): number {
  return ++composerTick;
}

/**
 * Holds a question until the chat's files can be searched (#413): resolves true when they are
 * ready, false when one of them failed. `signal` aborts when the wait is over for another reason
 * (Stop, a new chat, another thread); the answer no longer counts then.
 */
export type SubmitGate = (signal: AbortSignal) => Promise<boolean>;

/**
 * `startThread` refused: a thread is chosen whose history is not on screen (it failed to load,
 * or is still loading), so a new thread would replace it.
 */
export class ChatNotReadyError extends Error {
  constructor() {
    super('The chat on screen is not loaded.');
    this.name = 'ChatNotReadyError';
  }
}

/** How far a calculation has read: `done` of `total` documents. */
export interface ReadingProgress {
  done: number;
  total: number;
}

/** The `{done, total}` of a `calculation.reading` phase's meta, or null when it has none. */
function readingProgress(
  meta: Record<string, string | number> | undefined,
): ReadingProgress | null {
  const done = meta?.['done'];
  const total = meta?.['total'];
  return typeof done === 'number' && typeof total === 'number' && done >= 0 && total > 0
    ? { done: Math.min(done, total), total }
    : null;
}

/** A policy 403 or a refused pick, shown inline above the composer. */
export interface AccessNotice {
  code: AccessDeniedCode | typeof PICK_REFUSED;
  /** What to tell the user. */
  text: I18nText;
}

/**
 * The failure states the chat surface renders distinctly; `null` means no
 * surface-level error.
 *
 *   - `agent-skipped`      non-fatal per-agent error; the stream survived.
 *   - `all-agents-failed`  non-fatal agent errors, then `done` with an empty
 *                          answer.
 *   - `fusion-unavailable` fusion error event before the first token.
 *   - `fatal`              any other fatal error (stream setup, transport,
 *                          an HTTP error such as 401 or 429).
 *
 * The "network down" state is not represented here; it is read from
 * {@link ConnectivityService.online}, independent of the request lifecycle.
 */
export type ChatErrorKind = 'agent-skipped' | 'all-agents-failed' | 'fusion-unavailable' | 'fatal';

export interface ChatErrorState {
  kind: ChatErrorKind;
  /** What to tell the user. */
  text: I18nText;
  /** Technical reason (server message, transport error), for logs. */
  detail: string;
  /** Origin of a per-agent error. */
  source?: string;
}

@Service()
export class ChatService {
  private readonly api = inject(ApiService);
  private readonly threads = inject(ThreadsService);
  private readonly config = inject(CapabilitiesService);
  private readonly access = inject(CURRENT_ACCESS);
  private readonly agents = inject(AGENT_REGISTRY);
  private readonly i18n = inject(TranslocoService);

  /** Last thread loaded into the surface — used to skip redundant reloads. */
  private loadedThreadId: string | null = null;

  /**
   * Keeps the surface on the active thread of {@link ThreadsService}. Whenever
   * `activeThreadId` differs from the thread the surface shows, this switches:
   * a thread id cancels any in-flight answer and loads that thread's history
   * (which replaces `_messages` as it arrives); `null` — the active thread was
   * cleared elsewhere, e.g. deleted — empties the surface. A newer selection
   * aborts a load that is still in flight. A stream's `done` event binds the
   * surface to its thread first (`loadedThreadId`), so that thread is not
   * reloaded.
   */
  private readonly activeThread = rxResource<
    ThreadDetailResponse | null,
    { id: string | null } | undefined
  >({
    params: () => {
      const id = this.threads.activeThreadId();
      return id === this.loadedThreadId ? undefined : { id };
    },
    stream: ({ params: { id } }) => {
      if (id === null) {
        this.clearForNewChat();
        return of(null);
      }
      this.startThreadSwitch();
      return this.threadHistory(id);
    },
  });

  private readonly _messages = signal<ChatMessage[]>([]);
  private readonly _loading = signal<boolean>(false);
  private readonly _streaming = signal<boolean>(false);
  private readonly _phase = signal<StreamPhase | null>(null);
  private readonly _progress = signal<ReadingProgress | null>(null);
  private readonly _error = signal<string | null>(null);
  private readonly _errorState = signal<ChatErrorState | null>(null);
  private readonly _nonFatalAgents = signal<Set<string>>(new Set());
  private readonly _accessNotice = signal<AccessNotice | null>(null);
  private readonly _composerRestore = signal<ComposerText | null>(null);
  private readonly _selectedProjectId = signal<string | null>(null);
  /** The incognito session questions go to, or null for a normal (saved) conversation. */
  private readonly _incognitoSid = signal<string | null>(null);
  /** An incognito session is being created: no question may go out until it exists. */
  private readonly _incognitoPending = signal<boolean>(false);
  /** Called once when the gateway answers that the incognito session has ended. */
  private incognitoEnded: (() => void) | null = null;
  /** `loadedThreadId` as a signal, for the chat's files; null while another thread loads. */
  private readonly _threadId = signal<string | null>(null);
  /** Bumped whenever another conversation replaces the one on screen. */
  private readonly _surface = signal<number>(0);
  /** A question waits for the chat's files (SubmitGate). */
  private readonly _waitingForFiles = signal<boolean>(false);
  /** The question that waits for the chat's files, so Stop can give it back. */
  private waitingTurn: Turn | null = null;
  /** The gate of the chat's files while one is on its way (ChatConversationFiles). */
  private filesGate: (() => SubmitGate | undefined) | null = null;

  readonly messages = this._messages.asReadonly();
  /**
   * True while an answer streams in or a thread's history loads — not while
   * the surface merely empties because the active thread was cleared.
   */
  readonly loading = computed<boolean>(
    () =>
      this._loading() || (this.activeThread.isLoading() && this.threads.activeThreadId() !== null),
  );
  readonly streaming = this._streaming.asReadonly();
  readonly phase = this._phase.asReadonly();
  /** Documents read so far by a running calculation, or null (see ReadingProgress). */
  readonly progress = this._progress.asReadonly();
  /** Technical reason of the last failure (server message or transport error). */
  readonly error = this._error.asReadonly();
  /** Structured error state for distinct visual treatment. */
  readonly errorState = this._errorState.asReadonly();
  /** Non-fatal per-agent skips observed during the current stream. */
  readonly nonFatalAgents = this._nonFatalAgents.asReadonly();
  /** The gateway's capabilities, loaded by {@link CapabilitiesService}. */
  readonly capabilities = this.config.capabilities;

  /**
   * The project the next question is answered from, or null for the normal
   * sources. Null as well while projects are unavailable, whatever was chosen.
   */
  readonly projectId = computed<string | null>(() =>
    this.config.capabilities().projects?.available === true && this._incognitoSid() === null
      ? this._selectedProjectId()
      : null,
  );

  /**
   * The thread the conversation on screen belongs to: null for a new chat that has not been
   * saved yet, and while another thread's history loads.
   */
  readonly threadId = this._threadId.asReadonly();

  /** Changes whenever another conversation replaces the one on screen (new chat, thread, incognito). */
  readonly surface = this._surface.asReadonly();

  /** The question on screen waits until the chat's files are ready ("Reading the file…"). */
  readonly waitingForFiles = this._waitingForFiles.asReadonly();

  /** True while the conversation on screen is an incognito one (#252). */
  readonly incognito = computed<boolean>(() => this._incognitoSid() !== null);

  /** Why the composer is disabled (local chat not usable for this role), or null. */
  readonly askBlocked = computed<I18nText | null>(() => askBlockedText(this.access()));

  /** The last policy 403 on a question, until the next question, a new chat or dismissal. */
  readonly accessNotice = this._accessNotice.asReadonly();

  /**
   * A question to put back in the composer: the one a policy 403 or a pick refused.
   * Only ever moves on to a newer one, so the composer is never reset to an
   * older text.
   */
  readonly composerRestore = this._composerRestore.asReadonly();

  /** AbortController + subscription for the in-flight stream, if any. */
  private currentAbort: AbortController | null = null;
  private currentSub: Subscription | null = null;
  private currentAssistantId: string | null = null;

  /**
   * Submit a user question; `calculate` asks for a calculation over the
   * selected project's documents, and `picks` searches only those sources. If a stream is in
   * flight, abort it and start a new one (abort-and-replace; we never queue). With a `gate` the
   * question is shown at once and sent once the gate lets it through (see SubmitGate).
   */
  submit(
    question: string,
    mode: AskMode = 'answer',
    gate?: SubmitGate,
    picks: readonly SourcePick[] = [],
  ): void {
    const projectId = this.projectId();
    this.start(
      question,
      {
        ...(mode === 'calculate' ? { mode } : {}),
        ...(projectId ? { projectId } : {}),
        // An empty list is a 400: no picks is no field.
        ...(picks.length > 0 ? { picks: [...picks] } : {}),
      },
      gate,
    );
  }

  /** Asks `question` with the options `ask`, whatever the composer says now. */
  private start(question: string, ask: StoredAsk, gate?: SubmitGate): void {
    const trimmed = question.trim();
    if (!trimmed || this.askBlocked() || this._incognitoPending()) {
      return;
    }
    const turn = this.beginTurn(trimmed, ask);
    if (!gate) {
      this.sendTurn(turn);
      return;
    }
    this._waitingForFiles.set(true);
    this.waitingTurn = turn;
    const settle = (ok: boolean): void => {
      // Stopped, or replaced by another conversation or question: nothing more to do.
      if (turn.abort.signal.aborted || this.currentAbort !== turn.abort) {
        return;
      }
      this.waitingTurn = null;
      this._waitingForFiles.set(false);
      if (ok) {
        this.sendTurn(turn);
      } else {
        this.giveBack(turn);
      }
    };
    gate(turn.abort.signal).then(settle, () => settle(false));
  }

  /**
   * Gives the empty chat on screen a thread (POST /api/threads) and binds the surface to it
   * without reloading it, so a file can belong to the chat before its first question (#413).
   * The thread shows as "New chat" (in the user's language) until that question names it.
   * Fails with ChatNotReadyError while a chosen thread is not on screen, and when the chat is
   * incognito or was replaced while the thread was made: that thread is then deleted again.
   * Callers let the call finish (no unsubscribe), so a thread the gateway made is never left
   * behind empty.
   */
  startThread(): Observable<string> {
    if (this.loadedThreadId !== null || this.threads.activeThreadId() !== null) {
      return throwError(() => new ChatNotReadyError());
    }
    const surface = this._surface();
    // Titled in the user's language until the first question names it (the gateway renames
    // a thread without messages then).
    const title = this.i18n.translate('shell.sidebar.newChat');
    return this.api.createThread({ title }).pipe(
      map(({ thread }) => {
        if (surface !== this._surface() || this.loadedThreadId !== null || this.incognito()) {
          this.api.deleteThread(thread.id).subscribe({ error: () => undefined });
          throw new Error('The conversation changed while its thread was made.');
        }
        this.bindThread(thread.id);
        this.threads.adoptThread(thread);
        return thread.id;
      }),
    );
  }

  /**
   * Starts a new, empty incognito conversation in session `sid`: the surface is
   * cleared and no thread is active. `onEnded` runs when the gateway says the
   * session is gone.
   */
  enterIncognito(sid: string, onEnded: () => void): void {
    this._incognitoPending.set(false);
    this.threads.selectThread(null);
    this.clearForNewChat();
    this.bindThread(null);
    this._incognitoSid.set(sid);
    this.incognitoEnded = onEnded;
  }

  /**
   * While `on`, `submit` sends nothing: an incognito session is being created, and a
   * question sent now would be saved as a normal chat.
   */
  holdForIncognito(on: boolean): void {
    this._incognitoPending.set(on);
  }

  /**
   * Back to normal (saved) conversations: the incognito conversation leaves the surface,
   * and so does the composer's draft, which was written for the incognito chat.
   */
  leaveIncognito(): void {
    if (this._incognitoSid() === null) {
      return;
    }
    this._composerRestore.set({ tick: nextComposerTick(), value: '', picks: [] });
    this.clearForNewChat();
    this._incognitoSid.set(null);
    this.incognitoEnded = null;
  }

  /** Answers the next questions from project `id` only; null goes back to the normal sources. */
  selectProject(id: string | null): void {
    this._selectedProjectId.set(id);
  }

  /**
   * The chat's files register their gate (null when they go), so a retry waits for a file
   * that is still on its way, as a question from the composer does.
   */
  useFilesGate(gate: (() => SubmitGate | undefined) | null): void {
    this.filesGate = gate;
  }

  /**
   * Abort the in-flight stream; partial content + cancelled marker stay. A question that still
   * waits for the chat's files was never sent: it leaves the screen and goes back into the
   * composer.
   */
  cancel(): void {
    if (!this._streaming()) {
      return;
    }
    const waiting = this.waitingTurn;
    if (waiting) {
      this.giveBack(waiting);
      return;
    }
    this.abortInternal({ markCancelled: true });
    this.finalizeStream();
  }

  /**
   * Append a fully-formed assistant message produced outside the
   * chat-streaming pipeline (e.g. the document-tools flow). The message
   * is treated as terminal: no streaming, no tokens. Surfaces unchanged via
   * the standard `messages()` signal.
   */
  appendDocumentToolMessage(message: ChatMessage): void {
    this._messages.update((m) => [...m, message]);
  }

  /** Drop the last error state (used by retry button). */
  clearError(): void {
    this._error.set(null);
    this._errorState.set(null);
    this._nonFatalAgents.set(new Set());
  }

  /** Asks the last question again, with the options it was asked with. */
  retryLast(): void {
    const lastUser = [...this._messages()].reverse().find((m) => m.role === 'user');
    if (!lastUser) {
      return;
    }
    this.clearError();
    const ask = lastUser.ask ?? {};
    const searchesFiles =
      ask.mode !== 'calculate' && (!ask.picks || ask.picks.includes('conversation'));
    const gate = searchesFiles && !this.incognito() ? this.filesGate?.() : undefined;
    this.start(lastUser.content, ask, gate);
  }

  /**
   * Load a thread's persisted message history into the surface.
   *
   * Cancels any in-flight stream and replaces the messages signal with the
   * thread's stored turns. Errors leave the previous list intact. Selecting a
   * thread on {@link ThreadsService} does this by itself; this is the
   * on-demand variant.
   */
  loadThread(id: string): void {
    this.startThreadSwitch();
    this._loading.set(true);
    this.threadHistory(id)
      .pipe(
        catchError(() => of(null)),
        finalize(() => this._loading.set(false)),
      )
      .subscribe();
  }

  /**
   * Reset the surface for a fresh, thread-less conversation. Cancels any
   * in-flight stream, clears messages + phase + error, and unbinds the
   * `loadedThreadId` cursor so a subsequent `selectThread(null)` is a no-op.
   */
  clearForNewChat(): void {
    if (this._streaming()) {
      this.abortInternal({ markCancelled: false });
      this.finalizeStream();
    }
    this._messages.set([]);
    this._phase.set(null);
    this._progress.set(null);
    this.resetErrors();
    this._accessNotice.set(null);
    this.currentAssistantId = null;
    this.bindThread(null);
    this._surface.update((n) => n + 1);
  }

  /** Closes the inline notice of a refused question. */
  dismissAccessNotice(): void {
    this._accessNotice.set(null);
  }

  /** The gateway stored (or, with null, removed) the user's rating of an answer on screen. */
  recordFeedback(messageId: string, feedback: MessageFeedback | null): void {
    this._messages.update((msgs) =>
      msgs.map((m) =>
        m.stored?.messageId === messageId ? { ...m, feedback: feedback ?? undefined } : m,
      ),
    );
  }

  // ---------------------------------------------------------------- private

  /**
   * First half of a thread switch: an in-flight answer is cancelled (its
   * partial text stays, marked cancelled) and the last error is cleared: an error
   * block belongs to the conversation it was shown for.
   */
  private startThreadSwitch(): void {
    if (this._streaming()) {
      this.abortInternal({ markCancelled: true });
      this.finalizeStream();
    }
    this.resetErrors();
    // Another conversation is coming: the files of the one on screen go now, those of the
    // next one come with its history. `loadedThreadId` stays (the resource compares with it).
    this._threadId.set(null);
    this._surface.update((n) => n + 1);
  }

  /** Forgets the last failure and the skipped sources of the conversation on screen. */
  private resetErrors(): void {
    this._error.set(null);
    this._errorState.set(null);
    this._nonFatalAgents.set(new Set());
  }

  /** Binds the surface to thread `id` (null: no thread yet). */
  private bindThread(id: string | null): void {
    this.loadedThreadId = id;
    this._threadId.set(id);
  }

  /**
   * Second half: the thread's persisted history, which replaces the
   * conversation as soon as it arrives and binds the surface to the thread.
   * A failure keeps the previous list and is reported via `error`.
   */
  private threadHistory(id: string): Observable<ThreadDetailResponse> {
    return this.threads.loadDetail(id).pipe(
      tap({
        next: (history) => {
          const { messages, failure } = restoreHistory(history.messages);
          this._messages.set(messages);
          this.bindThread(id);
          if (failure) {
            // The gateway recorded the failure: show the block the live failure showed, and
            // retry in this thread.
            this._errorState.set(failure);
          }
        },
        error: (err: unknown) => this._error.set(this.describeError(err)),
      }),
    );
  }

  /**
   * Shows the question with the answer's placeholder and makes it the turn in flight (a turn
   * still in flight is cancelled). Nothing is sent yet: see sendTurn.
   */
  private beginTurn(question: string, ask: StoredAsk): Turn {
    if (this._streaming()) {
      this.abortInternal({ markCancelled: true });
    }
    // A question that waited for files is replaced (abort-and-replace), not given back.
    this.waitingTurn = null;
    this._waitingForFiles.set(false);
    const userMsg = this.makeUserMsg(question, ask);
    const assistantMsg = this.makeAssistantPlaceholder();
    this.currentAssistantId = assistantMsg.id;
    this._messages.update((m) => [...m, userMsg, assistantMsg]);
    this._error.set(null);
    this._errorState.set(null);
    this._accessNotice.set(null);
    this._nonFatalAgents.set(new Set());
    this._loading.set(true);
    this._streaming.set(true);
    this._phase.set(null);
    this._progress.set(null);
    const abort = new AbortController();
    this.currentAbort = abort;
    return { question, ask, userMsg, assistantMsg, abort };
  }

  /**
   * The question was not asked: the files it waited for did not get ready (the file's chip says
   * why), or the gateway refused it before it started (`notice` says why), so nothing was
   * answered or saved. The question and its placeholder leave the surface, and the question goes
   * back into the composer with its picks and mode.
   */
  private giveBack(turn: Turn, notice: AccessNotice | null = null): void {
    const ids = [turn.userMsg.id, turn.assistantMsg.id];
    this._messages.update((msgs) => msgs.filter((m) => !ids.includes(m.id)));
    if (notice) {
      this._accessNotice.set(notice);
    }
    this._composerRestore.set({
      tick: nextComposerTick(),
      value: turn.question,
      picks: turn.ask.picks ?? [],
      mode: turn.ask.mode ?? 'answer',
    });
    this.abortInternal({ markCancelled: false });
    this.finalizeStream();
  }

  /** The language the page shows now. */
  private pageLanguage(): AskRequest['language'] {
    const lang = this.i18n.getActiveLang();
    return isAppLang(lang) ? lang : DEFAULT_LANG;
  }

  /** Sends the turn's question and streams the answer into its placeholder. */
  private sendTurn(turn: Turn): void {
    const { question } = turn;
    const { mode, projectId, picks } = turn.ask;
    const incognitoSid = this._incognitoSid();
    const activeThread = this.threads.activeThreadId();
    const picked = picks?.length ? { picks } : {};
    // `projectId` and `sources` exclude each other; this composer sends no `sources`.
    const req: AskRequest = {
      question,
      ...(activeThread ? { threadId: activeThread } : {}),
      ...(projectId ? { projectId } : {}),
      ...picked,
      ...(mode === 'calculate' ? { mode, language: this.pageLanguage() } : {}),
    };
    const ac = turn.abort;

    // Incognito: the question and its picks only, to the session's route (nothing is saved).
    const events = incognitoSid
      ? this.api.streamIncognitoChat(incognitoSid, { question, ...picked }, ac.signal)
      : this.api.streamChat(req, ac.signal);
    this.currentSub = events
      .pipe(
        catchError((err: unknown) => {
          if (
            incognitoSid &&
            err instanceof StreamHttpError &&
            bodyCode(err.body) === 'incognito_session_not_found'
          ) {
            this.handleFatal(errorText(err), 'incognito session ended');
            this.incognitoEnded?.();
          } else if (err instanceof AccessDeniedError) {
            // The capabilities load again (ApiService reported the denial).
            this.giveBack(turn, {
              code: err.body.code,
              text: accessDeniedText(err.body, this.agents()),
            });
          } else if (picks?.length && isPickRefusal(err)) {
            this.giveBack(turn, {
              code: PICK_REFUSED,
              text: i18nText(`errors.api.${PICK_REFUSED}`),
            });
          } else {
            if (
              projectId &&
              projectId === this._selectedProjectId() &&
              err instanceof StreamHttpError &&
              bodyCode(err.body) === 'project_not_found'
            ) {
              // The project is gone (deleted elsewhere): back to the normal sources.
              this._selectedProjectId.set(null);
            }
            this.handleFatal(errorText(err), this.describeError(err));
          }
          return of<StreamEvent | null>(null);
        }),
      )
      .subscribe({
        next: (evt) => {
          if (!evt) {
            return;
          }
          this.handleStreamEvent(evt);
        },
        complete: () => this.finalizeStream(),
      });
  }

  private handleStreamEvent(evt: StreamEvent): void {
    switch (evt.type) {
      case 'phase':
        this._phase.set(evt.phase);
        if (evt.phase === 'calculation.reading') {
          this._progress.set(readingProgress(evt.meta));
        }
        return;
      case 'token':
        this.appendToken(evt.text);
        return;
      case 'done':
        this.finishAssistant({
          citations: evt.citations,
          snippets: evt.snippets,
          interrupted: evt.interrupted === true,
          answerCode: evt.answerCode,
          uncited: evt.uncited === true,
          questionFilters: evt.questionFilters,
          missingSources: evt.missingSources,
          stored: this.incognito() ? undefined : evt.thread,
        });
        if (evt.thread && !this.incognito()) {
          // Persist-side effect: align active thread + refresh sidebar list.
          this.bindThread(evt.thread.threadId);
          this.threads.onChatDoneWithThread(evt.thread.threadId);
        }
        // Done arrived but the assistant produced no answer after agent
        // errors: a distinct inline state, so the user can retry.
        this.detectAllAgentsFailed();
        return;
      case 'error':
        if (evt.threadId && !this.incognito()) {
          // The stream ends without `done`, but the question was stored: bind to its thread
          // and refresh the list as `done` would, so the next question does not start another.
          this.bindThread(evt.threadId);
          this.threads.onChatDoneWithThread(evt.threadId);
        }
        this.handleErrorEvent(evt);
        return;
    }
  }

  private appendToken(text: string): void {
    const id = this.currentAssistantId;
    if (!id) {
      return;
    }
    this._messages.update((msgs) =>
      msgs.map((m) => (m.id === id ? { ...m, content: m.content + text } : m)),
    );
  }

  /**
   * A stream `error` event: fusion failures get their own state, `fatal`
   * ends the answer, the gateway's `no_sources_reached` is left to the
   * `no_results` answer that follows it, and anything else is a non-fatal
   * agent warning the stream survives. A context overflow (#318) or a busy
   * model (#300) is not an unavailable model: it ends the answer with its own
   * text.
   */
  private handleErrorEvent(evt: ErrorEvent): void {
    if (evt.code === 'fusion_context_overflow' || evt.code === 'fusion_busy') {
      this.handleFatal(streamErrorText(evt.code), evt.message);
    } else if (evt.source === 'fusion') {
      // The fusion model is required for any answer.
      this.handleFusionUnavailable(evt.message);
    } else if (evt.source === 'fatal') {
      this.handleFatal(streamErrorText(evt.code), evt.message);
    } else if (evt.source === 'gateway' && evt.code === 'no_sources_reached') {
      // Not a skipped source: no agent returned a snippet, and the gateway's
      // `no_results` answer that follows says so.
      return;
    } else {
      // Non-fatal: the gateway keeps going. Tracked for the inline
      // "source skipped" notice above the answer.
      this.trackAgentSkip(evt.source, evt.message);
    }
  }

  private finishAssistant(payload: {
    citations: ChatMessage['citations'];
    snippets: ChatMessage['snippets'];
    interrupted?: boolean;
    answerCode?: ChatMessage['answerCode'];
    uncited?: boolean;
    questionFilters?: ChatMessage['questionFilters'];
    missingSources?: ChatMessage['missingSources'];
    stored?: ChatMessage['stored'];
  }): void {
    const id = this.currentAssistantId;
    if (!id) {
      return;
    }
    this._messages.update((msgs) =>
      msgs.map((m) =>
        m.id === id
          ? {
              ...m,
              streaming: false,
              citations: payload.citations,
              snippets: payload.snippets,
              ...(payload.interrupted ? { interrupted: true } : {}),
              ...(payload.answerCode ? { answerCode: payload.answerCode } : {}),
              ...(payload.uncited ? { uncited: true } : {}),
              ...(payload.questionFilters ? { questionFilters: payload.questionFilters } : {}),
              ...(payload.missingSources ? { missingSources: payload.missingSources } : {}),
              ...(payload.stored ? { stored: payload.stored } : {}),
            }
          : m,
      ),
    );
  }

  /**
   * Keep text that already streamed in as a partial answer, instead of
   * swapping it for an error bubble — the user may have been reading it.
   * Returns false when there is no text to keep, so the caller falls back to
   * its regular error treatment.
   */
  private keepPartialAnswer(): boolean {
    const id = this.currentAssistantId;
    if (!id) {
      return false;
    }
    const msg = this._messages().find((m) => m.id === id);
    if (!msg || msg.role !== 'assistant' || msg.content.trim().length === 0) {
      return false;
    }
    this._messages.update((msgs) =>
      msgs.map((m) => (m.id === id ? { ...m, streaming: false, interrupted: true } : m)),
    );
    return true;
  }

  /**
   * Track a non-fatal per-agent error so the message list can render
   * "source X skipped" above the answer. Stays until the next submit() or
   * clearError().
   */
  private trackAgentSkip(source: string, message: string): void {
    if (!this.incognito()) {
      console.warn(`[chat.stream] non-fatal ${source} error:`, message);
    }
    this._nonFatalAgents.update((set) => {
      const next = new Set(set);
      next.add(source);
      return next;
    });
    // Only set the "agent-skipped" state if no harder error has already won.
    if (!this._errorState() || this._errorState()?.kind === 'agent-skipped') {
      this._errorState.set({
        kind: 'agent-skipped',
        text: i18nText('errors.chat.agentSkipped'),
        detail: message,
        source,
      });
    }
  }

  /**
   * After a `done` event, detect the case where agents were skipped AND the
   * assistant produced no content: "tried but everything broke", not a
   * successful (possibly empty) answer.
   */
  private detectAllAgentsFailed(): void {
    const id = this.currentAssistantId;
    if (!id) {
      return;
    }
    const msg = this._messages().find((m) => m.id === id);
    if (!msg || msg.role !== 'assistant') {
      return;
    }
    const empty = msg.content.trim().length === 0;
    const hadSkips = this._nonFatalAgents().size > 0;
    if (empty && hadSkips) {
      this._errorState.set({
        kind: 'all-agents-failed',
        text: i18nText('errors.chat.allFailed.title'),
        detail: '',
      });
    }
  }

  /**
   * The fusion model is unavailable: drop the placeholder and show only the
   * dedicated inline error block (retry, a hint for administrators). An
   * error bubble in its place would repeat the same title and retry (#272).
   *
   * When tokens already arrived the model was demonstrably available, so
   * that block would be wrong: keep the partial answer marked as
   * interrupted instead. Current gateways send `done` + `interrupted` for
   * that case; this guards fusion-side error chunks.
   */
  private handleFusionUnavailable(message: string): void {
    if (this.keepPartialAnswer()) {
      if (!this.incognito()) {
        console.warn('[chat.stream] fusion failed mid-answer, keeping partial text:', message);
      }
      this.abortInternal({ markCancelled: false });
      this.finalizeStream();
      return;
    }
    const id = this.currentAssistantId;
    this._error.set(message);
    this._errorState.set({
      kind: 'fusion-unavailable',
      text: i18nText('errors.stream.fusion_unavailable'),
      detail: message,
    });
    if (id) {
      this._messages.update((msgs) => msgs.filter((m) => m.id !== id));
    }
    this.abortInternal({ markCancelled: false });
    this.finalizeStream();
  }

  private handleFatal(text: I18nText, message: string): void {
    // Drop the in-flight assistant placeholder and show only the inline error
    // block, keeping prior conversation history intact: an error bubble would
    // repeat its text and retry (#272). Text that already streamed in (e.g.
    // the connection dropped mid-answer) stays as a partial answer; the error
    // block below it still offers a retry.
    const id = this.currentAssistantId;
    const keptPartial = this.keepPartialAnswer();
    this._error.set(message);
    this._errorState.set({ kind: 'fatal', text, detail: message });
    if (id && !keptPartial) {
      this._messages.update((msgs) => msgs.filter((m) => m.id !== id));
    }
    this.abortInternal({ markCancelled: false });
    this.finalizeStream();
  }

  private abortInternal(opts: { markCancelled: boolean }): void {
    if (this.currentAbort && !this.currentAbort.signal.aborted) {
      this.currentAbort.abort();
    }
    this.currentSub?.unsubscribe();
    if (opts.markCancelled) {
      const id = this.currentAssistantId;
      if (id) {
        this._messages.update((msgs) =>
          msgs.map((m) =>
            m.id === id && m.role === 'assistant' && m.streaming
              ? { ...m, streaming: false, cancelled: true }
              : m,
          ),
        );
      }
    }
  }

  private finalizeStream(): void {
    this.waitingTurn = null;
    this._waitingForFiles.set(false);
    this.currentAbort = null;
    this.currentSub = null;
    this.currentAssistantId = null;
    this._loading.set(false);
    this._streaming.set(false);
    this._phase.set(null);
    this._progress.set(null);
  }

  private newId(): string {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID();
    }
    return `msg-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  }

  private describeError(err: unknown): string {
    if (err && typeof err === 'object' && 'message' in err) {
      const msg = (err as { message?: unknown }).message;
      if (typeof msg === 'string') {
        return msg;
      }
    }
    return 'Unknown error';
  }

  private makeUserMsg(content: string, ask: StoredAsk): ChatMessage {
    return {
      id: this.newId(),
      role: 'user',
      content,
      createdAt: Date.now(),
      ...(Object.keys(ask).length > 0 ? { ask } : {}),
    };
  }

  private makeAssistantPlaceholder(): ChatMessage {
    return {
      id: this.newId(),
      role: 'assistant',
      content: '',
      streaming: true,
      createdAt: Date.now(),
    };
  }
}

/** A question on screen with its answer's placeholder, and the handle that stops it. */
interface Turn {
  question: string;
  /** The options it is asked with. */
  ask: StoredAsk;
  userMsg: ChatMessage;
  assistantMsg: ChatMessage;
  abort: AbortController;
}

/**
 * True when the gateway refused the picks themselves: nothing to search in them (409), or a
 * source that no longer exists (400 with `field` `picks`).
 */
function isPickRefusal(err: unknown): boolean {
  if (!(err instanceof StreamHttpError)) {
    return false;
  }
  return (
    bodyCode(err.body) === PICK_REFUSED ||
    (err.status === 400 && (err.body as { field?: unknown } | null)?.field === 'picks')
  );
}

/**
 * A thread's persisted history as the surface shows it. A recorded failure (role `error`) and an
 * answer that was stored empty are no answer: neither is shown as a message. When the history
 * ends with one of them, `failure` is the error block the chat showed right after the failure
 * (#389). A history that ends with a question alone has none: the answer was stopped before its
 * first token, is still being made elsewhere, or is not stored yet.
 */
function restoreHistory(stored: ThreadMessage[]): {
  messages: ChatMessage[];
  failure: ChatErrorState | null;
} {
  const messages = stored
    .filter((m): m is ThreadMessage & { role: ChatMessageRole } => m.role !== 'error')
    .filter((m) => m.role === 'user' || m.content.trim().length > 0)
    .map(threadMessageToChatMessage);
  const last = stored.at(-1);
  let failure: ChatErrorState | null = null;
  if (last?.role === 'error') {
    failure = recordedFailure(last.content);
  } else if (last?.role === 'assistant' && !last.interrupted && last.content.trim().length === 0) {
    failure = recordedFailure(null);
  }
  return { messages, failure };
}

/**
 * The error block of a recorded failure with stream error code `code`, as the live stream shows
 * it (handleErrorEvent): a failed fusion model has its own block, other codes the `fatal` block
 * with their text. Anything else (no code, the free text of an older gateway) is generic.
 */
function recordedFailure(code: string | null): ChatErrorState {
  if (code === 'fusion_unavailable' || code === 'fusion_error') {
    return {
      kind: 'fusion-unavailable',
      text: i18nText('errors.stream.fusion_unavailable'),
      detail: '',
    };
  }
  const known =
    code !== null &&
    code !== 'no_sources_reached' &&
    (STREAM_ERROR_CODES as readonly string[]).includes(code)
      ? (code as StreamErrorCode)
      : 'stream_failed';
  return { kind: 'fatal', text: streamErrorText(known), detail: '' };
}

/** Maps a persisted ThreadMessage to the in-memory ChatMessage shape. */
function threadMessageToChatMessage(m: ThreadMessage & { role: ChatMessageRole }): ChatMessage {
  return {
    id: m.id,
    role: m.role,
    content: m.content,
    createdAt: m.createdAt,
    citations: m.citations,
    snippets: m.snippets,
    ...(m.interrupted ? { interrupted: true } : {}),
    ...(m.uncited ? { uncited: true } : {}),
    ...(m.ask ? { ask: m.ask } : {}),
    ...(m.questionFilters ? { questionFilters: m.questionFilters } : {}),
    ...(m.role === 'assistant' ? { stored: { threadId: m.threadId, messageId: m.id } } : {}),
    ...(m.feedback ? { feedback: m.feedback } : {}),
  };
}
