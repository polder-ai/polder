/**
 * Incognito chat (#252, ADR 0020): one incognito session of this tab, its files,
 * and the conversation in it.
 *
 *   - `offered`: the capabilities carry `incognito.available`; without it the
 *     page shows no toggle and no sidebar entry.
 *   - `start()` opens a session (POST /api/incognito/sessions) and always starts a
 *     new, empty conversation (ChatService.enterIncognito). A session that is
 *     already open is left first, asking first when it holds something.
 *   - `requestLeave()` asks before an incognito chat with questions or files is
 *     left (the page renders the question from `confirmOpen`), then `leave()`
 *     ends the session (DELETE): the gateway deletes its questions and files.
 *   - While a session is open a heartbeat goes out every
 *     `session.heartbeatSeconds`; on `pagehide` (tab closed, page reloaded) a
 *     beacon asks the gateway to end the session.
 *   - While the session is being created no question can be sent
 *     (ChatService.holdForIncognito); `leave()` during that time abandons the
 *     start, and the session is ended as soon as the gateway creates it.
 *   - Leaving or losing the session empties the composer
 *     (ChatService.leaveIncognito), so a typed draft cannot go to a saved chat.
 *   - When the gateway no longer knows the session (idle time, restart, a
 *     heartbeat that came too late), the conversation leaves the screen and
 *     `notice` says the chat ended and its questions and files were deleted
 *     from Polder.
 *
 * Nothing of a session (its id, questions, file names) is written to
 * localStorage, sessionStorage, the URL, the thread list, or the console: it
 * lives in this service's signals only.
 */

import { DOCUMENT, DestroyRef, Service, computed, inject, signal } from '@angular/core';
import {
  type IncognitoSession,
  type Upload,
  isProjectDocumentErrorCode,
} from '@polder-ai/shared-types';
import { Subscription } from 'rxjs';

import { bodyCode } from '../i18n/error-texts';
import { type I18nText, i18nText } from '../i18n/i18n-text';
import { ApiService } from './api.service';
import { CapabilitiesService } from './capabilities.service';
import type { ChatUpload, ChatUploadPhase } from './chat-project-uploads.service';
import { ChatService } from './chat.service';
import { checkProjectFile, projectErrorText, uploadLimits } from './projects.util';

/** How often the session's files are read again while one of them is still being prepared. */
const FILE_POLL_MS = 2000;

/** The text when the gateway no longer knows the session. */
const ENDED_TEXT: I18nText = i18nText('errors.api.incognito_session_not_found');

/** A file of the session as the page tracks it: sent, or still on its way. */
interface IncognitoFile {
  key: number;
  file: File;
  /** The upload's id once the gateway stored it. */
  uploadId: string | null;
  phase: ChatUploadPhase;
  reason: I18nText | null;
}

function phaseOf(upload: Upload): ChatUploadPhase {
  switch (upload.status) {
    case 'ready':
      return 'ready';
    case 'failed':
      return 'failed';
    case 'indexing':
      return 'indexing';
    default:
      return 'reading';
  }
}

function isNotFound(err: unknown): boolean {
  const body = (err as { error?: unknown } | null)?.error;
  return bodyCode(body) === 'incognito_session_not_found';
}

@Service()
export class IncognitoService {
  private readonly api = inject(ApiService);
  private readonly chat = inject(ChatService);
  private readonly capabilities = inject(CapabilitiesService);
  private readonly view = inject(DOCUMENT).defaultView;

  private readonly _session = signal<IncognitoSession | null>(null);
  private readonly _files = signal<IncognitoFile[]>([]);
  private readonly _notice = signal<I18nText | null>(null);
  private readonly _starting = signal<boolean>(false);
  private readonly _confirmOpen = signal<boolean>(false);
  private pendingLeave: ((ok: boolean) => void) | null = null;
  private heartbeatTimer: ReturnType<typeof setInterval> | null = null;
  private pollTimer: ReturnType<typeof setTimeout> | null = null;
  private calls = new Subscription();
  private seq = 0;
  /**
   * Counts session starts: a create call whose number is no longer the current one was
   * abandoned (the user left the page or the chat first), and its session is ended at once.
   */
  private startGen = 0;

  /** The capabilities offer incognito chats to this user. */
  readonly offered = computed<boolean>(
    () => this.capabilities.capabilities().incognito?.available === true,
  );
  /** An incognito session is open in this tab. */
  readonly active = computed<boolean>(() => this._session() !== null);
  /** A session is being opened. */
  readonly starting = this._starting.asReadonly();
  /** Why the last incognito chat ended or could not start; null when there is nothing to say. */
  readonly notice = this._notice.asReadonly();
  /** The question "leave this incognito chat?" is open. */
  readonly confirmOpen = this._confirmOpen.asReadonly();
  /** The session's files as composer chips. */
  readonly uploads = computed<ChatUpload[]>(() =>
    this._files().map((f) => ({
      key: f.key,
      name: f.file.name,
      file: f.file,
      projectId: '',
      projectName: '',
      phase: f.phase,
      percent: null,
      reason: f.reason,
      retryable: false,
      conflictIds: [],
      duplicate: false,
      notReplaced: 0,
    })),
  );
  /** Leaving now loses something: a question or a file. */
  readonly hasContent = computed<boolean>(
    () => this.active() && (this.chat.messages().length > 0 || this._files().length > 0),
  );

  constructor() {
    const onPageHide = (): void => this.sendLeaveBeacon();
    this.view?.addEventListener('pagehide', onPageHide);
    inject(DestroyRef).onDestroy(() => {
      this.view?.removeEventListener('pagehide', onPageHide);
      this.leave();
    });
  }

  /**
   * Opens a new incognito session with an empty conversation. An open one is
   * left first (asking when it holds something); a refusal keeps it.
   */
  async start(): Promise<void> {
    if (!this.offered() || this._starting()) {
      return;
    }
    if (!(await this.requestLeave())) {
      return;
    }
    this._notice.set(null);
    this._starting.set(true);
    // Until the session exists no question may go out: it would be saved as a normal chat.
    this.chat.holdForIncognito(true);
    const gen = ++this.startGen;
    // Not in `calls`: an abandoned create must still answer, so its session can be ended.
    this.api.createIncognitoSession().subscribe({
      next: ({ session }) => {
        if (gen !== this.startGen) {
          this.api.endIncognitoSession(session.id).subscribe({ error: () => undefined });
          return;
        }
        this._starting.set(false);
        this._session.set(session);
        this._files.set([]);
        this.chat.enterIncognito(session.id, () => this.ended());
        this.startHeartbeat(session.heartbeatSeconds);
      },
      error: (err: unknown) => {
        if (gen !== this.startGen) {
          return;
        }
        this._starting.set(false);
        this.chat.holdForIncognito(false);
        this._notice.set(projectErrorText(err));
      },
    });
  }

  /**
   * Resolves true once no incognito session is open: at once when none is, or
   * when it holds nothing; otherwise after the user answers the question.
   */
  requestLeave(): Promise<boolean> {
    if (!this.active()) {
      return Promise.resolve(true);
    }
    if (!this.hasContent()) {
      this.leave();
      return Promise.resolve(true);
    }
    this.pendingLeave?.(false);
    this._confirmOpen.set(true);
    return new Promise<boolean>((resolve) => {
      this.pendingLeave = resolve;
    });
  }

  /** The user's answer to "leave this incognito chat?". */
  answerLeave(ok: boolean): void {
    const resolve = this.pendingLeave;
    this.pendingLeave = null;
    this._confirmOpen.set(false);
    if (ok) {
      this.leave();
    }
    resolve?.(ok);
  }

  /** Ends the session now, without asking: the gateway deletes its questions and files. */
  leave(): void {
    if (this._starting()) {
      // The create call is still out: its session is ended as soon as it arrives.
      this.startGen += 1;
      this._starting.set(false);
      this.chat.holdForIncognito(false);
      return;
    }
    const session = this._session();
    if (!session) {
      return;
    }
    this.close();
    // Failing that, the gateway ends the session itself once the heartbeat stops.
    this.api.endIncognitoSession(session.id).subscribe({ error: () => undefined });
  }

  /** Closes the notice. */
  dismissNotice(): void {
    this._notice.set(null);
  }

  /** Adds `file` to the session; its chip follows it until it can be asked about. */
  add(file: File): void {
    const session = this._session();
    if (!session) {
      return;
    }
    const key = ++this.seq;
    const refused = checkProjectFile(file, uploadLimits(this.capabilities.capabilities().projects));
    this._files.update((list) => [
      ...list,
      {
        key,
        file,
        uploadId: null,
        phase: refused ? 'failed' : 'uploading',
        reason: refused,
      },
    ]);
    if (refused) {
      return;
    }
    this.calls.add(
      this.api.uploadIncognitoFile(session.id, file).subscribe({
        next: ({ upload }) => {
          this.patch(key, { uploadId: upload.id, phase: phaseOf(upload) });
          this.schedulePoll();
        },
        error: (err: unknown) => {
          if (isNotFound(err)) {
            this.ended();
            return;
          }
          this.patch(key, { phase: 'failed', reason: projectErrorText(err) });
        },
      }),
    );
  }

  /** Takes a file's chip away and deletes the file from the session when it got there. */
  remove(key: number): void {
    const session = this._session();
    const entry = this._files().find((f) => f.key === key);
    this._files.update((list) => list.filter((f) => f.key !== key));
    if (!session || !entry?.uploadId) {
      return;
    }
    this.calls.add(
      this.api.removeIncognitoFile(session.id, entry.uploadId).subscribe({
        error: (err: unknown) => {
          if (isNotFound(err)) {
            this.ended();
          }
        },
      }),
    );
  }

  // ---------------------------------------------------------------- private

  /** The gateway no longer knows the session: everything of it leaves the screen. */
  private ended(): void {
    if (!this._session()) {
      return;
    }
    this.close();
    this._notice.set(ENDED_TEXT);
  }

  /** Forgets the session in this tab: timers, files, the conversation. */
  private close(): void {
    this.stopTimers();
    this.calls.unsubscribe();
    this.calls = new Subscription();
    this._session.set(null);
    this._files.set([]);
    this.chat.leaveIncognito();
    if (this._confirmOpen()) {
      this.answerLeave(false);
    }
  }

  private sendLeaveBeacon(): void {
    const session = this._session();
    const nav = this.view?.navigator;
    if (!session || !nav || typeof nav.sendBeacon !== 'function') {
      return;
    }
    nav.sendBeacon(this.api.incognitoEndBeaconUrl(session.id));
  }

  private startHeartbeat(seconds: number): void {
    this.stopTimers();
    const ms = Math.max(1, seconds) * 1000;
    this.heartbeatTimer = setInterval(() => {
      const session = this._session();
      if (!session) {
        return;
      }
      this.calls.add(
        this.api.incognitoHeartbeat(session.id).subscribe({
          error: (err: unknown) => {
            if (isNotFound(err)) {
              this.ended();
            }
          },
        }),
      );
    }, ms);
  }

  /** Reads the session's files again while one of them is still being prepared. */
  private schedulePoll(): void {
    if (this.pollTimer !== null) {
      return;
    }
    this.pollTimer = setTimeout(() => {
      this.pollTimer = null;
      const session = this._session();
      if (!session) {
        return;
      }
      this.calls.add(
        this.api.getIncognitoSession(session.id).subscribe({
          next: (res) => this.applyUploads(res.session.uploads),
          error: (err: unknown) => {
            if (isNotFound(err)) {
              this.ended();
            } else {
              this.schedulePoll();
            }
          },
        }),
      );
    }, FILE_POLL_MS);
  }

  private applyUploads(uploads: readonly Upload[]): void {
    const byId = new Map(uploads.map((u) => [u.id, u]));
    this._files.update((list) =>
      list.map((f) => {
        const upload = f.uploadId ? byId.get(f.uploadId) : undefined;
        if (!upload) {
          return f;
        }
        const phase = phaseOf(upload);
        const reason =
          phase === 'failed'
            ? i18nText(
                isProjectDocumentErrorCode(upload.errorCode)
                  ? `projects.document.error.${upload.errorCode}`
                  : 'errors.unknown',
              )
            : f.reason;
        return { ...f, phase, reason };
      }),
    );
    if (this._files().some((f) => f.phase === 'reading' || f.phase === 'indexing')) {
      this.schedulePoll();
    }
  }

  private patch(key: number, change: Partial<IncognitoFile>): void {
    this._files.update((list) => list.map((f) => (f.key === key ? { ...f, ...change } : f)));
  }

  private stopTimers(): void {
    if (this.heartbeatTimer !== null) {
      clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
    if (this.pollTimer !== null) {
      clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
  }
}
