/**
 * The files of the chat on screen (#413, ADR 0024): "Add to this chat (only
 * you)" in the composer's "+" menu, a dropped file, and the chips that show
 * them until the chat is deleted.
 *
 * Provided by the chat page (one store per page, `autoProvided: false`), so
 * its calls and polling end with the page.
 *
 * A chat's files live in a hidden project bound to its thread. Adding a file:
 *   1. an empty new chat first gets its thread (ChatService.startThread, which
 *      binds the page to it; the sidebar shows it as "New chat" until the
 *      first question names it). While the first answer of a new chat is still
 *      streaming, the file waits for the thread that answer creates;
 *   2. the chat's project is found or created (ProjectsService.conversation);
 *   3. the file is sent with ProjectUploadService and its status polled with
 *      ProjectPollingService, with the checks and texts of a project upload.
 * The chips walk through the phases of ChatProjectUploads.
 *
 * The store follows the conversation on screen (ChatService.surface and
 * threadId): another thread, a new chat or incognito takes the chips away and
 * cancels what is still on its way; a thread that comes on screen shows its
 * files (GET /api/projects/conversations/:threadId; 404 means it has none).
 * Removing a chip deletes its document from the chat, without asking (as in
 * incognito); a failed delete brings the chip back with the reason.
 *
 * `whenReady` is the SubmitGate of a question asked while a file is still on
 * its way: it lets the question through once the files are ready, and holds
 * it back (false) when one of them failed. The store registers it with
 * ChatService (`useFilesGate`), so a retry waits the same way.
 *
 * Only while `offered` (projects available, the role grants `documents` with
 * a usable chat, not incognito) does the store read or add files. Failures
 * that the gateway words for a project ("This project holds the maximum…")
 * are said about this chat instead. No file name is logged.
 */

import { HttpErrorResponse } from '@angular/common/http';
import { DestroyRef, Service, computed, effect, inject, signal, untracked } from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';
import {
  type ProjectDocument,
  type ProjectNameConflictChoice,
  type UploadProjectDocumentResponse,
  isProjectDocumentErrorCode,
} from '@polder-ai/shared-types';
import { Subscription } from 'rxjs';

import { bodyCode } from '../i18n/error-texts';
import { type I18nText, i18nText } from '../i18n/i18n-text';
import { CURRENT_ACCESS, documentsOffered } from './access.util';
import { CapabilitiesService } from './capabilities.service';
import type { ChatUpload, ChatUploadPhase } from './chat-project-uploads.service';
import { ChatNotReadyError, ChatService } from './chat.service';
import { ProjectPollingService, type ProjectStatusPoller } from './project-polling.service';
import { ProjectUploadService } from './project-upload.service';
import { ProjectsService } from './projects.service';
import { checkProjectFile, isPendingStatus, projectErrorText, uploadLimits } from './projects.util';

/** Phases in which a file is still on its way: a question waits for it. */
const WAITING: readonly ChatUploadPhase[] = ['uploading', 'reading', 'indexing', 'conflict'];

function isWaiting(upload: ChatUpload): boolean {
  return WAITING.includes(upload.phase);
}

/** Project texts of the gateway's codes, and how they read for the files of a chat. */
const CHAT_ERROR_KEYS: Readonly<Record<string, string>> = {
  'errors.api.project_document_limit_reached': 'chat.upload.error.documentLimit',
  'errors.api.project_storage_limit_reached': 'chat.upload.error.storageLimit',
  'errors.api.project_file_too_large': 'chat.upload.error.tooLarge',
  'errors.api.project_type_not_allowed': 'chat.upload.error.typeNotAllowed',
  'errors.api.project_document_not_found': 'chat.upload.error.documentNotFound',
  'errors.api.project_not_found': 'chat.upload.error.projectNotFound',
  'errors.api.project_agent_unavailable': 'chat.upload.error.agentUnavailable',
  'errors.api.project_agent_error': 'chat.upload.error.agentError',
};

/** A project failure's text, said about this chat where the project text would name a project. */
function chatText(text: I18nText): I18nText {
  const key = CHAT_ERROR_KEYS[text.key];
  return key ? i18nText(key) : text;
}

/** The text for a failed call of the chat's files. */
function chatErrorText(err: unknown): I18nText {
  return err instanceof ChatNotReadyError
    ? i18nText('chat.upload.chatNotReady')
    : chatText(projectErrorText(err));
}

/** A question that waits for the files that were on their way when it was asked. */
interface Waiter {
  keys: ReadonlySet<number>;
  done: (ok: boolean) => void;
}

@Service({ autoProvided: false })
export class ChatConversationFiles {
  private readonly chat = inject(ChatService);
  private readonly capabilities = inject(CapabilitiesService);
  private readonly projects = inject(ProjectsService);
  private readonly uploader = inject(ProjectUploadService);
  private readonly polling = inject(ProjectPollingService);
  private readonly i18n = inject(TranslocoService);
  private readonly access = inject(CURRENT_ACCESS);

  private readonly _uploads = signal<ChatUpload[]>([]);
  private readonly _announcement = signal<string>('');
  private readonly _refreshFailed = signal<boolean>(false);

  private seq = 0;
  /** The conversation the chips belong to (ChatService.surface). */
  private surface: number | null = null;
  /** The chat's thread; null while the conversation on screen has none yet. */
  private threadId: string | null = null;
  /** The thread whose files are known (read, or the chat got its thread from a file). */
  private knownFor: string | null = null;
  /**
   * Counts resets: a thread made for a conversation that has gone since is not taken (W5,
   * ChatService.startThread then deletes it again).
   */
  private gen = 0;
  /** The chat's own project, once known. */
  private projectId: string | null = null;
  /** Finding or making the thread and the project; null when nothing is on its way. */
  private ensuring: Subscription | null = null;
  /** GET of the chat's files when the chat came on screen. */
  private loading: Subscription | null = null;
  /** Chips whose file waits for the chat's project before it can be sent. */
  private readonly awaitingProject = new Set<number>();
  /** The call of each upload in flight, by chip key. */
  private readonly calls = new Map<number, Subscription>();
  /** The document of each chip, by chip key. */
  private readonly documents = new Map<number, string>();
  private poller: ProjectStatusPoller | null = null;
  private waiters: Waiter[] = [];

  readonly uploads = this._uploads.asReadonly();
  /** The text for the page's polite live region. */
  readonly announcement = this._announcement.asReadonly();
  /** A status refresh failed; polling goes on. */
  readonly refreshFailed = this._refreshFailed.asReadonly();
  /** A chat can keep files: projects are available, the role grants `documents`, not incognito. */
  readonly offered = computed<boolean>(
    () =>
      this.capabilities.capabilities().projects?.available === true &&
      documentsOffered(this.access()) &&
      !this.chat.incognito(),
  );
  /** A file is still on its way: a question asked now waits for it (`whenReady`). */
  readonly pending = computed<boolean>(() => this._uploads().some(isWaiting));

  private readonly limits = computed(() => uploadLimits(this.capabilities.capabilities().projects));

  constructor() {
    effect(() => {
      const surface = this.chat.surface();
      const threadId = this.chat.threadId();
      const offered = this.offered();
      // Read so a file that waits for the first answer's thread goes on once the answer ends,
      // and so the deferral in ensureProject follows both signals it reads.
      this.chat.streaming();
      this.chat.waitingForFiles();
      untracked(() => this.follow(surface, threadId, offered));
    });
    this.chat.useFilesGate(() =>
      this.pending() ? (signal: AbortSignal) => this.whenReady(signal) : undefined,
    );
    inject(DestroyRef).onDestroy(() => {
      this.chat.useFilesGate(null);
      this.reset();
    });
  }

  /** Adds `file` to the chat on screen; a refused file shows as a failed chip. */
  add(file: File): void {
    if (!this.offered()) {
      return;
    }
    const key = ++this.seq;
    const base = this.chip(key, file.name, file);
    const problem = checkProjectFile(file, this.limits());
    if (problem) {
      this.update((all) => [
        ...all,
        { ...base, phase: 'failed', percent: null, reason: problem, retryable: false },
      ]);
      return;
    }
    this.update((all) => [...all, base]);
    this.announce('chat.upload.announce.chatStarted', { name: file.name });
    this.send(key);
  }

  /** Sends a failed file again. */
  retry(key: number): void {
    const item = this.find(key);
    if (item?.phase === 'failed' && item.retryable) {
      this.patch(key, { phase: 'uploading', percent: 0, reason: null });
      this.send(key);
    }
  }

  /** Sends a file whose name the chat already holds again, with the user's choice. */
  resolveConflict(key: number, choice: ProjectNameConflictChoice): void {
    const item = this.find(key);
    if (item?.phase === 'conflict') {
      this.start(key, choice, choice === 'replace' ? item.conflictIds : []);
    }
  }

  /**
   * Takes the chip away and deletes its document from the chat (without asking, as in
   * incognito); an upload still being sent is cancelled.
   */
  remove(key: number): void {
    const item = this.find(key);
    if (!item) {
      return;
    }
    const documentId = this.documents.get(key) ?? null;
    // Every chip of that document goes: a duplicate shows the same one.
    const keys = this._uploads()
      .filter((u) => u.key === key || (documentId && this.documents.get(u.key) === documentId))
      .map((u) => u.key);
    for (const k of keys) {
      this.calls.get(k)?.unsubscribe();
      this.calls.delete(k);
      this.awaitingProject.delete(k);
      this.documents.delete(k);
    }
    this.update((all) => all.filter((u) => !keys.includes(u.key)));
    // The live region said the file was ready; now it says the file went.
    this.announce('chat.upload.announce.chatRemoved', { name: item.name });
    const projectId = this.projectId;
    if (!documentId || !projectId) {
      return;
    }
    // Not cancelled with the conversation: a delete that was asked for should happen.
    this.projects.removeDocument(projectId, documentId).subscribe({
      error: (err: unknown) => {
        if (
          this.projectId !== projectId ||
          (err instanceof HttpErrorResponse && bodyCode(err.error) === 'project_document_not_found')
        ) {
          return;
        }
        // Still in the chat: the chip comes back and says so; removing it again tries again.
        this.documents.set(key, documentId);
        this.update((all) => [
          ...all,
          {
            ...item,
            phase: 'failed',
            percent: null,
            retryable: false,
            reason: i18nText('chat.upload.notRemoved', { reason: chatErrorText(err) }),
          },
        ]);
      },
    });
  }

  /**
   * SubmitGate of a question asked now: true once the files that are on their way are ready
   * (a chip taken away no longer counts), false as soon as one of them failed.
   */
  whenReady(signal: AbortSignal): Promise<boolean> {
    const keys = new Set(
      this._uploads()
        .filter(isWaiting)
        .map((u) => u.key),
    );
    return new Promise<boolean>((resolve) => {
      if (signal.aborted) {
        resolve(false);
        return;
      }
      const waiter: Waiter = {
        keys,
        done: (ok) => {
          this.waiters = this.waiters.filter((w) => w !== waiter);
          signal.removeEventListener('abort', onAbort);
          resolve(ok);
        },
      };
      const onAbort = (): void => waiter.done(false);
      signal.addEventListener('abort', onAbort);
      this.waiters.push(waiter);
      this.settleWaiters();
    });
  }

  // ---------------------------------------------------------------- private

  /** Keeps the chips with the conversation on screen; reads its files only while offered. */
  private follow(surface: number, threadId: string | null, offered: boolean): void {
    if (surface !== this.surface) {
      // Another conversation (or the first run): what belonged to the previous one goes.
      this.reset();
      this.surface = surface;
    }
    if (threadId !== null && threadId !== this.threadId) {
      if (this.threadId !== null) {
        // Another thread without another conversation: not expected, start over.
        this.reset();
      }
      // The chat got its thread: from its history, its first answer, or startThread.
      this.threadId = threadId;
      if (this.awaitingProject.size > 0) {
        // Its first answer made it while a file waited: it has no other files.
        this.knownFor = threadId;
      }
    }
    if (offered && this.threadId !== null && this.knownFor !== this.threadId) {
      this.knownFor = this.threadId;
      this.load(this.threadId);
    }
    this.ensureProject();
  }

  /** Shows the files the chat already has. */
  private load(threadId: string): void {
    this.loading?.unsubscribe();
    this.loading = this.projects.conversationDetail(threadId).subscribe({
      next: (res) => {
        this.loading = null;
        if (this.threadId !== threadId) {
          return;
        }
        this.projectId = res.project.id;
        const known = new Set(this.documents.values());
        const loaded = res.documents
          .filter((doc) => !known.has(doc.id))
          .map((doc) => {
            const key = ++this.seq;
            this.documents.set(key, doc.id);
            // Only the name is known: such a chip is never sent again (not retryable).
            return {
              ...this.chip(key, doc.name, new File([], doc.name)),
              ...this.state(doc),
              retryable: false,
            };
          });
        // Files added while the list was on its way stay after the ones the chat had.
        this.update((all) => [...loaded, ...all]);
        if (loaded.some((u) => u.phase === 'reading' || u.phase === 'indexing')) {
          this.pollerFor(res.project.id).schedule();
        }
      },
      // 404: the chat has no files. Any other failure shows none either; adding one still works.
      error: () => {
        this.loading = null;
      },
    });
  }

  /** Sends the chip's file once the chat's project is known; finds or makes it first. */
  private send(key: number): void {
    if (this.projectId) {
      this.start(key);
      return;
    }
    this.awaitingProject.add(key);
    this.ensureProject();
  }

  /** Finds or makes the chat's thread and project for the files that wait for them. */
  private ensureProject(): void {
    if (this.ensuring || this.awaitingProject.size === 0) {
      return;
    }
    if (this.projectId) {
      this.startAwaiting();
      return;
    }
    const known = this.threadId;
    if (known === null && this.chat.streaming() && !this.chat.waitingForFiles()) {
      // The first answer of a new chat is on its way and makes the thread: wait for it.
      return;
    }
    if (known === null) {
      this.makeThread();
      return;
    }
    const call = new Subscription();
    this.ensuring = call;
    call.add(
      this.projects.conversation(known).subscribe({
        next: (res) => {
          if (this.ensuring === call) {
            this.ensuring = null;
          }
          this.projectId = res.project.id;
          this.startAwaiting();
        },
        error: (err: unknown) => {
          if (this.ensuring === call) {
            this.ensuring = null;
          }
          this.failAwaiting(err);
        },
      }),
    );
  }

  /**
   * Gives the empty chat its thread. The call is never cancelled, also not when the
   * conversation goes meanwhile: ChatService.startThread then deletes the thread it made,
   * where a cancelled call would leave it behind empty.
   */
  private makeThread(): void {
    const gen = this.gen;
    const marker = new Subscription();
    this.ensuring = marker;
    this.chat.startThread().subscribe({
      next: (id) => {
        if (gen !== this.gen) {
          return;
        }
        this.ensuring = null;
        this.threadId = id;
        // A new thread has no files but the ones on their way.
        this.knownFor = id;
        this.ensureProject();
      },
      error: (err: unknown) => {
        if (gen !== this.gen) {
          return;
        }
        this.ensuring = null;
        this.failAwaiting(err);
      },
    });
  }

  /** The files that waited for the thread or the project fail; Try again starts over. */
  private failAwaiting(err: unknown): void {
    const reason = chatErrorText(err);
    for (const k of this.awaitingProject) {
      this.patch(k, { phase: 'failed', percent: null, reason, retryable: true });
    }
    this.awaitingProject.clear();
  }

  private startAwaiting(): void {
    const keys = [...this.awaitingProject];
    this.awaitingProject.clear();
    for (const k of keys) {
      this.start(k);
    }
  }

  private start(key: number, choice?: ProjectNameConflictChoice, replaceIds: string[] = []): void {
    const item = this.find(key);
    const projectId = this.projectId;
    if (!item || !projectId) {
      return;
    }
    this.calls.get(key)?.unsubscribe();
    this.documents.delete(key);
    this.patch(key, {
      phase: 'uploading',
      percent: 0,
      reason: null,
      conflictIds: [],
      duplicate: false,
      notReplaced: 0,
    });
    // Stored before subscribing: a call that ends at once must still find itself in the map.
    const call = new Subscription();
    this.calls.set(key, call);
    call.add(
      this.uploader.send(projectId, item.file, choice, replaceIds).subscribe({
        next: (step) => {
          if (!this.find(key)) {
            return;
          }
          switch (step.kind) {
            case 'progress':
              this.patch(key, { percent: step.percent });
              break;
            case 'conflict':
              this.patch(key, { phase: 'conflict', percent: null, conflictIds: step.conflictIds });
              break;
            case 'failed':
              this.patch(key, { phase: 'failed', percent: null, reason: chatText(step.reason) });
              break;
            case 'done':
              this.done(key, step.response, step.notReplaced);
              break;
          }
        },
        complete: () => {
          if (this.calls.get(key) === call) {
            this.calls.delete(key);
          }
        },
      }),
    );
  }

  /** The upload's answer: the chip follows its document, or goes when the chat shows it already. */
  private done(key: number, response: UploadProjectDocumentResponse, notReplaced: number): void {
    const doc = response.document;
    // A replace deleted older documents: their chips go.
    const replaced = new Set(response.replacedDocumentIds ?? []);
    if (replaced.size > 0) {
      const gone = this._uploads()
        .filter((u) => u.key !== key && replaced.has(this.documents.get(u.key) ?? ''))
        .map((u) => u.key);
      for (const k of gone) {
        this.documents.delete(k);
      }
      this.update((all) => all.filter((u) => !gone.includes(u.key)));
    }
    const duplicate = response.outcome === 'duplicate';
    const shown = [...this.documents.entries()].some(([k, id]) => k !== key && id === doc.id);
    if (duplicate && shown) {
      // The chat already shows this file: one chip is enough.
      const name = this.find(key)?.name ?? doc.name;
      this.update((all) => all.filter((u) => u.key !== key));
      this.announce('chat.upload.announce.chatDuplicate', { name });
      return;
    }
    this.documents.set(key, doc.id);
    this.patch(key, { duplicate, notReplaced });
    this.apply(key, doc);
  }

  /** The chip's phase and reason for a document's status. */
  private state(doc: ProjectDocument): Pick<ChatUpload, 'phase' | 'percent' | 'reason'> {
    if (doc.status === 'failed') {
      return {
        phase: 'failed',
        percent: null,
        reason: isProjectDocumentErrorCode(doc.errorCode)
          ? i18nText(`projects.document.error.${doc.errorCode}`)
          : i18nText('errors.unknown'),
      };
    }
    if (isPendingStatus(doc.status)) {
      return {
        phase: doc.status === 'indexing' ? 'indexing' : 'reading',
        percent: null,
        reason: null,
      };
    }
    return { phase: 'ready', percent: null, reason: null };
  }

  /** Takes a document's status into its chip, and polls while it is still processed. */
  private apply(key: number, doc: ProjectDocument): void {
    const item = this.find(key);
    if (!item) {
      return;
    }
    const next = this.state(doc);
    if (next.phase === 'failed') {
      this.patch(key, { ...next, retryable: false });
      return;
    }
    this.patch(key, next);
    if (next.phase === 'ready') {
      if (item.phase !== 'ready') {
        const announce = item.duplicate
          ? 'chat.upload.announce.chatDuplicate'
          : 'chat.upload.announce.ready';
        this.announce(announce, { name: item.name });
      }
      return;
    }
    const poller = this.pollerFor(doc.projectId);
    // The chip's own answer is newer than a poll that is on its way.
    poller.markChanged();
    poller.schedule();
  }

  private pollerFor(projectId: string): ProjectStatusPoller {
    if (!this.poller) {
      this.poller = this.polling.create({
        projectId: () => this.projectId ?? projectId,
        shouldPoll: () => this.processing().length > 0,
        onDetail: (detail) => {
          for (const item of this.processing()) {
            const doc = detail.documents.find((d) => d.id === this.documents.get(item.key));
            if (doc) {
              this.apply(item.key, doc);
            } else {
              this.patch(item.key, {
                phase: 'failed',
                percent: null,
                retryable: false,
                reason: i18nText('chat.upload.goneChat'),
              });
            }
          }
        },
        onGone: (err) => {
          for (const item of this.processing()) {
            this.patch(item.key, {
              phase: 'failed',
              percent: null,
              retryable: false,
              reason: chatErrorText(err),
            });
          }
        },
        onFailed: (failed) => this._refreshFailed.set(failed),
      });
    }
    return this.poller;
  }

  /** The chips whose document is still being processed. */
  private processing(): ChatUpload[] {
    return this._uploads().filter(
      (u) => this.documents.has(u.key) && (u.phase === 'reading' || u.phase === 'indexing'),
    );
  }

  /** Forgets the conversation's files: calls, polling, chips; a waiting question is let go. */
  private reset(): void {
    this.gen++;
    this.knownFor = null;
    this.ensuring?.unsubscribe();
    this.ensuring = null;
    this.loading?.unsubscribe();
    this.loading = null;
    for (const call of this.calls.values()) {
      call.unsubscribe();
    }
    this.calls.clear();
    this.awaitingProject.clear();
    this.documents.clear();
    this.poller?.destroy();
    this.poller = null;
    this.threadId = null;
    this.projectId = null;
    this._refreshFailed.set(false);
    for (const waiter of [...this.waiters]) {
      waiter.done(false);
    }
    this._uploads.set([]);
  }

  private chip(key: number, name: string, file: File): ChatUpload {
    return {
      key,
      name,
      file,
      projectId: '',
      projectName: '',
      phase: 'uploading',
      percent: 0,
      reason: null,
      retryable: true,
      conflictIds: [],
      duplicate: false,
      notReplaced: 0,
    };
  }

  private find(key: number): ChatUpload | undefined {
    return this._uploads().find((u) => u.key === key);
  }

  private patch(key: number, change: Partial<ChatUpload>): void {
    this.update((all) => all.map((u) => (u.key === key ? { ...u, ...change } : u)));
  }

  /** Every change of the chips goes through here, so a waiting question learns of it. */
  private update(fn: (all: ChatUpload[]) => ChatUpload[]): void {
    this._uploads.update(fn);
    this.settleWaiters();
  }

  private settleWaiters(): void {
    for (const waiter of [...this.waiters]) {
      const mine = this._uploads().filter((u) => waiter.keys.has(u.key));
      if (mine.some((u) => u.phase === 'failed')) {
        waiter.done(false);
      } else if (!mine.some(isWaiting)) {
        waiter.done(true);
      }
    }
  }

  /** As ChatProjectUploads: the same text again is cleared first, so it is read out again. */
  private announce(key: string, params: Record<string, string>): void {
    const text = this.i18n.translate(key, params);
    if (this._announcement() === text) {
      this._announcement.set('');
      queueMicrotask(() => this._announcement.set(text));
      return;
    }
    this._announcement.set(text);
  }
}
