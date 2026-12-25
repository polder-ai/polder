/**
 * Files the user adds to a project from the chat composer ("+" menu), each
 * shown as a chip until it is ready to ask about.
 *
 * Provided by the chat page (one store per page, `autoProvided: false`), so its
 * uploads and pollers end with the page.
 *
 * A chip walks through `uploading` (with the real share of bytes sent) ->
 * `reading` (document queued or parsing) -> `indexing` -> `ready`, or ends in
 * `failed` (with the reason and, unless sending again cannot help, Try
 * again) or `conflict` (the project holds another file with this name:
 * replace or keep both, the same choice as on the project page, #314). A file
 * whose content the project already holds is `ready` with `duplicate` set.
 * The upload call and its outcome are ProjectUploadService's; the status
 * polling is ProjectPollingService's, one poller per project with a chip that
 * waits.
 *
 * With no project chosen and `capabilities.uploads.autoTarget` `personal` (a
 * user who is not an administrator, ADR 0020), `inboxDefault` is true and an
 * upload goes to the user's personal inbox, found or created first through
 * ProjectsService.inbox.
 *
 * A refused file (too big, wrong type) is a failed chip and never opens or creates the inbox. A
 * project that "Answer from" names but the project list does not hold (not loaded yet, or gone)
 * is never replaced by the inbox: `projectPending` is true, the menu says so, and a file added
 * meanwhile is a failed chip that asks to try again (#404).
 *
 * An upload goes to the project "Answer from" shows when the file is added. The
 * selection is never changed by an upload: when the user chose another project
 * meanwhile (a project answers only from itself, ADR 0017), the announcement
 * for a file that is ready says in which project it is and where to choose it.
 * Starting an upload, and a file becoming ready, are announced through
 * `announcement`, which the page renders in one polite live region; failures
 * are shown by the chip as an alert instead.
 */

import { DestroyRef, Service, computed, inject, signal } from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';
import {
  type ProjectDocument,
  type ProjectNameConflictChoice,
  isProjectDocumentErrorCode,
} from '@polder-ai/shared-types';
import { Subscription } from 'rxjs';

import { type I18nText, i18nText } from '../i18n/i18n-text';
import { CapabilitiesService } from './capabilities.service';
import { ChatService } from './chat.service';
import { ProjectPollingService, type ProjectStatusPoller } from './project-polling.service';
import { ProjectUploadService } from './project-upload.service';
import { ProjectsService } from './projects.service';
import {
  acceptAttribute,
  checkProjectFile,
  isPendingStatus,
  projectErrorText,
  uploadLimits,
} from './projects.util';

/**
 * Where a chip's file is. `waiting` (shared documents folder only, ChatSharedUploads): written,
 * waiting for the next index run to pick it up.
 */
export type ChatUploadPhase =
  'uploading' | 'waiting' | 'reading' | 'indexing' | 'ready' | 'conflict' | 'failed';

export interface ChatUpload {
  key: number;
  name: string;
  file: File;
  projectId: string;
  projectName: string;
  phase: ChatUploadPhase;
  /** `uploading`: share of the bytes sent (0 to 100); null when the browser does not know. */
  percent: number | null;
  /** `failed`: why. */
  reason: I18nText | null;
  /** `failed`: sending the file again can help (false: it was refused, or its document failed). */
  retryable: boolean;
  /** `conflict`: the ids of the documents with that name, as the gateway listed them. */
  conflictIds: string[];
  /** `ready`: the project already held this content, nothing was added. */
  duplicate: boolean;
  /** How many older documents a replace could not delete. */
  notReplaced: number;
  /** The target is the user's personal inbox: texts and labels say so, not "project". */
  inbox?: boolean;
  /** The file goes to the shared documents folder (ChatSharedUploads), not to a project. */
  shared?: boolean;
  /** Shared, `indexing`: files done of total in the index run's current phase, when known. */
  run?: { done: number; total: number } | null;
}

@Service({ autoProvided: false })
export class ChatProjectUploads {
  private readonly chat = inject(ChatService);
  private readonly capabilities = inject(CapabilitiesService);
  private readonly projects = inject(ProjectsService);
  private readonly uploader = inject(ProjectUploadService);
  private readonly polling = inject(ProjectPollingService);
  private readonly i18n = inject(TranslocoService);

  private readonly _uploads = signal<ChatUpload[]>([]);
  private readonly _announcement = signal<string>('');
  private readonly _refreshFailed = signal<boolean>(false);

  private seq = 0;
  /** The call of each upload in flight, by chip key. */
  private readonly calls = new Map<number, Subscription>();
  /** The document each chip waits for, by chip key. */
  private readonly documents = new Map<number, string>();
  private readonly pollers = new Map<string, ProjectStatusPoller>();
  /** POST /api/projects/inbox calls in flight; cancelled with the page. */
  private readonly inboxCalls = new Subscription();

  readonly uploads = this._uploads.asReadonly();
  /** The text for the page's polite live region. */
  readonly announcement = this._announcement.asReadonly();
  /** A status refresh failed; polling goes on. */
  readonly refreshFailed = this._refreshFailed.asReadonly();

  /** Projects are usable for this user: the menu offers the upload. */
  readonly offered = computed<boolean>(
    () => this.capabilities.capabilities().projects?.available === true,
  );
  /** The project "Answer from" points at (where an upload goes), or null. */
  readonly target = computed<{ id: string; name: string } | null>(() => {
    const id = this.chat.projectId();
    if (!id) {
      return null;
    }
    const project = this.projects.projects().find((p) => p.id === id);
    if (!project) {
      return null;
    }
    return { id, name: project.inbox ? this.i18n.translate('projects.inboxName') : project.name };
  });
  /** The project "Answer from" points at is the personal inbox. */
  readonly targetIsInbox = computed<boolean>(() => {
    const id = this.chat.projectId();
    return id !== null && this.projects.projects().some((p) => p.id === id && p.inbox === true);
  });
  /**
   * A project is chosen under "Answer from" but the project list does not hold it (not loaded
   * yet, or gone): no upload target. The inbox never takes its place.
   */
  readonly projectPending = computed<boolean>(
    () => this.offered() && !!this.chat.projectId() && this.target() === null,
  );
  /** No project chosen, and uploads go to the personal inbox (ADR 0020). */
  readonly inboxDefault = computed<boolean>(
    () =>
      this.offered() &&
      !this.chat.projectId() &&
      this.capabilities.capabilities().uploads?.autoTarget === 'personal',
  );
  /** Value of the file input's `accept`. */
  readonly accept = computed<string>(() => acceptAttribute(this.limits().allowedExtensions));

  private readonly limits = computed(() => uploadLimits(this.capabilities.capabilities().projects));

  constructor() {
    inject(DestroyRef).onDestroy(() => {
      this.inboxCalls.unsubscribe();
      for (const call of this.calls.values()) {
        call.unsubscribe();
      }
      this.calls.clear();
      for (const poller of this.pollers.values()) {
        poller.destroy();
      }
      this.pollers.clear();
    });
  }

  /** Adds `file` to the project the composer answers from; a refused file shows as a failed chip. */
  add(file: File): void {
    const target = this.target();
    if (target) {
      this.addTo(file, target, this.targetIsInbox());
      return;
    }
    if (this.projectPending()) {
      this.addFailed(file, { id: '', name: '' }, i18nText('chat.upload.projectPending'));
      return;
    }
    if (!this.inboxDefault()) {
      return;
    }
    // A file the page refuses anyway must not create an empty inbox.
    const problem = checkProjectFile(file, this.limits());
    if (problem) {
      this.addFailed(file, { id: '', name: this.inboxName() }, problem, true);
      return;
    }
    const call = this.projects.inbox().subscribe({
      next: (res) => this.addTo(file, { id: res.project.id, name: this.inboxName() }, true),
      // Shown as a failed chip, like a refused upload; adding the file again tries again.
      error: () =>
        this.addFailed(
          file,
          { id: '', name: this.inboxName() },
          i18nText('chat.upload.inboxFailed'),
          true,
        ),
    });
    this.inboxCalls.add(call);
  }

  /** A chip that ended before it started: nothing was sent, and sending again cannot help. */
  private addFailed(
    file: File,
    target: { id: string; name: string },
    reason: I18nText,
    inbox = false,
  ): void {
    const key = ++this.seq;
    this._uploads.update((all) => [
      ...all,
      {
        ...this.chip(key, file, target, inbox),
        phase: 'failed',
        percent: null,
        reason,
        retryable: false,
      },
    ]);
  }

  private inboxName(): string {
    return this.i18n.translate('projects.inboxName');
  }

  private chip(
    key: number,
    file: File,
    target: { id: string; name: string },
    inbox = false,
  ): ChatUpload {
    return {
      ...(inbox ? { inbox: true } : {}),
      key,
      name: file.name,
      file,
      projectId: target.id,
      projectName: target.name,
      phase: 'uploading',
      percent: 0,
      reason: null,
      retryable: true,
      conflictIds: [],
      duplicate: false,
      notReplaced: 0,
    };
  }

  private addTo(file: File, target: { id: string; name: string }, inbox = false): void {
    const problem = checkProjectFile(file, this.limits());
    if (problem) {
      this.addFailed(file, target, problem, inbox);
      return;
    }
    const key = ++this.seq;
    this._uploads.update((all) => [...all, this.chip(key, file, target, inbox)]);
    this.start(key);
  }

  /** Sends a failed file again. */
  retry(key: number): void {
    const item = this.find(key);
    if (item?.phase === 'failed' && item.retryable) {
      this.start(key);
    }
  }

  /** Sends a file whose name is taken again, with the user's choice. */
  resolveConflict(key: number, choice: ProjectNameConflictChoice): void {
    const item = this.find(key);
    if (item?.phase !== 'conflict') {
      return;
    }
    this.start(key, choice, choice === 'replace' ? item.conflictIds : []);
  }

  /** Takes the chip away; an upload still being sent is cancelled. */
  remove(key: number): void {
    this.calls.get(key)?.unsubscribe();
    this.calls.delete(key);
    this.documents.delete(key);
    this._uploads.update((all) => all.filter((u) => u.key !== key));
  }

  private start(key: number, choice?: ProjectNameConflictChoice, replaceIds: string[] = []): void {
    const item = this.find(key);
    if (!item) {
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
    this.announce(this.announceKey('started', item), {
      name: item.name,
      project: item.projectName,
    });
    // Stored before subscribing: a call that ends at once must still find itself in the map.
    const call = new Subscription();
    this.calls.set(key, call);
    const sending = this.uploader.send(item.projectId, item.file, choice, replaceIds).subscribe({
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
            this.patch(key, { phase: 'failed', percent: null, reason: step.reason });
            break;
          case 'done': {
            const res = step.response;
            this.documents.set(key, res.document.id);
            this.patch(key, {
              duplicate: res.outcome === 'duplicate',
              notReplaced: step.notReplaced,
            });
            this.apply(key, res.document);
            break;
          }
        }
      },
      complete: () => {
        // Only this call's own entry: a retry may have stored a newer one under the same key.
        if (this.calls.get(key) === call) {
          this.calls.delete(key);
        }
      },
    });
    call.add(sending);
  }

  /** Takes a document's status into its chip, and starts polling while it is still processed. */
  private apply(key: number, doc: ProjectDocument): void {
    const item = this.find(key);
    if (!item) {
      return;
    }
    if (doc.status === 'failed') {
      this.patch(key, {
        phase: 'failed',
        percent: null,
        retryable: false,
        reason: isProjectDocumentErrorCode(doc.errorCode)
          ? i18nText(`projects.document.error.${doc.errorCode}`)
          : i18nText('errors.unknown'),
      });
      return;
    }
    if (isPendingStatus(doc.status)) {
      this.patch(key, { phase: doc.status === 'indexing' ? 'indexing' : 'reading', percent: null });
      const poller = this.pollerFor(item.projectId);
      // The chip's own answer is newer than a poll that is on its way.
      poller.markChanged();
      poller.schedule();
      return;
    }
    this.patch(key, { phase: 'ready', percent: null });
    this.becameReady(key);
  }

  private becameReady(key: number): void {
    const item = this.find(key);
    if (!item) {
      return;
    }
    const params = { name: item.name, project: item.projectName };
    if (item.duplicate) {
      this.announce(this.announceKey('duplicate', item), params);
    } else if (this.chat.projectId() === item.projectId) {
      this.announce(this.announceKey('ready', item), params);
    } else {
      // The user chose another "Answer from" since the file was added: that choice stays.
      this.announce(this.announceKey('readyElsewhere', item), params);
    }
  }

  /** The announcement for a chip: the personal inbox has its own wording, not "project". */
  private announceKey(kind: string, item: ChatUpload): string {
    return `chat.upload.announce.${kind}${item.inbox ? 'Inbox' : ''}`;
  }

  private pollerFor(projectId: string): ProjectStatusPoller {
    let poller = this.pollers.get(projectId);
    if (!poller) {
      poller = this.polling.create({
        projectId: () => projectId,
        shouldPoll: () => this.waiting(projectId).length > 0,
        onDetail: (detail) => {
          for (const item of this.waiting(projectId)) {
            const doc = detail.documents.find((d) => d.id === this.documents.get(item.key));
            if (doc) {
              this.apply(item.key, doc);
            } else {
              this.patch(item.key, {
                phase: 'failed',
                percent: null,
                retryable: false,
                reason: i18nText('chat.upload.gone'),
              });
            }
          }
        },
        onGone: (err) => {
          for (const item of this.waiting(projectId)) {
            this.patch(item.key, {
              phase: 'failed',
              percent: null,
              retryable: false,
              reason: projectErrorText(err),
            });
          }
        },
        onFailed: (failed) => this._refreshFailed.set(failed),
      });
      this.pollers.set(projectId, poller);
    }
    return poller;
  }

  /** The chips of a project that wait for its documents to be processed. */
  private waiting(projectId: string): ChatUpload[] {
    return this._uploads().filter(
      (u) => u.projectId === projectId && (u.phase === 'reading' || u.phase === 'indexing'),
    );
  }

  private find(key: number): ChatUpload | undefined {
    return this._uploads().find((u) => u.key === key);
  }

  private patch(key: number, change: Partial<ChatUpload>): void {
    this._uploads.update((all) => all.map((u) => (u.key === key ? { ...u, ...change } : u)));
  }

  /**
   * Puts the text in the live region. The same text again is first cleared and set in the
   * next microtask: a region whose text did not change is not read out again.
   */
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
