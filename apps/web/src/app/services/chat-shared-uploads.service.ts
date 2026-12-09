/**
 * Files an administrator adds to the shared documents folder from the chat
 * composer ("+" menu, ADR 0020), each shown as a chip until everyone can ask
 * about it.
 *
 * Provided by the chat page (one store per page, `autoProvided: false`), so its
 * uploads and polling end with the page.
 *
 * Offered only while the gateway says so (`capabilities.uploads.autoTarget` is
 * `documents-folder`: an administrator whose documents folder the filesystem
 * agent can write to). The gateway decides; this is a UX hint.
 *
 * Before the first file the page asks for a one-time confirmation that names
 * the folder (`IndexStatus.uploadsFolder`, read with the admin-only index
 * status); `confirmed` remembers the answer in this browser, per user and per
 * folder (sharedUploadConfirmedKey, which keeps a digest of the path, not the
 * path itself), so another administrator, or a changed
 * `uploads.subfolder` or first root, asks again. The folder is read once the
 * upload is offered, so the answer is known before the click that needs it.
 *
 * A chip walks through `uploading` (with the real share of bytes sent) ->
 * `waiting` ("Waiting for the next index run") -> `reading` / `indexing` (with
 * the run's file counters when it has them) -> `ready`, or ends in `failed`.
 * The status comes from `GET /api/uploads/:id`, polled every
 * PROJECT_POLL_INTERVAL_MS while the upload still changes by itself. Removing
 * a chip only takes it off the list: the file stays in the folder.
 *
 * Starting an upload and a file becoming ready are announced through
 * `announcement`, which the page renders in a polite live region; failures are
 * shown by the chip as an alert instead. No file name is logged.
 */

import { HttpClient, HttpErrorResponse, HttpEventType } from '@angular/common/http';
import {
  DOCUMENT,
  DestroyRef,
  Service,
  computed,
  effect,
  inject,
  signal,
  untracked,
} from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';
import {
  type CreateUploadResponse,
  type GetUploadResponse,
  PROJECT_UPLOAD_FIELD,
  type Upload,
  isProjectDocumentErrorCode,
} from '@polder-ai/shared-types';
import { Subscription } from 'rxjs';

import { environment } from '../../environments/environment';
import { bodyCode, errorText } from '../i18n/error-texts';
import { type I18nText, i18nText } from '../i18n/i18n-text';
import { CapabilitiesService } from './capabilities.service';
import type { ChatUpload } from './chat-project-uploads.service';
import { CURRENT_USER_ID } from './identity.service';
import { IndexStatusService } from './index-status.service';
import { PROJECT_POLL_INTERVAL_MS } from './project-polling.service';
import { acceptAttribute, checkProjectFile, projectErrorText, uploadLimits } from './projects.util';

/** Prefix of the localStorage keys of the one-time confirmation (sharedUploadConfirmedKey). */
export const SHARED_UPLOAD_CONFIRMED_KEY_PREFIX = 'polder.sharedUploadConfirmed';

/**
 * localStorage key: `userId` confirmed adding files to the shared folder at `folderPath`.
 * The user id is percent-encoded, so it cannot run into the next part; the folder is kept only
 * as its folderDigest, so the browser's storage never holds the path.
 */
export function sharedUploadConfirmedKey(userId: string, folderPath: string): string {
  return `${SHARED_UPLOAD_CONFIRMED_KEY_PREFIX}:${encodeURIComponent(userId)}:${folderDigest(folderPath)}`;
}

/**
 * FNV-1a (32 bit) of the UTF-8 bytes of `folderPath`, as 8 hex digits. It only has to tell one
 * user's folders apart, and it is synchronous (crypto.subtle is async, and missing outside a
 * secure context), so `confirmed` can stay a computed signal.
 */
export function folderDigest(folderPath: string): string {
  let hash = 0x811c9dc5;
  for (const byte of new TextEncoder().encode(folderPath)) {
    hash = Math.imul(hash ^ byte, 0x01000193);
  }
  return (hash >>> 0).toString(16).padStart(8, '0');
}

/** The folder for the confirmation: its path, or null when it could not be read. */
export type SharedFolder = { path: string } | null;

@Service({ autoProvided: false })
export class ChatSharedUploads {
  private readonly http = inject(HttpClient);
  private readonly capabilities = inject(CapabilitiesService);
  private readonly indexStatus = inject(IndexStatusService);
  private readonly i18n = inject(TranslocoService);
  private readonly interval = inject(PROJECT_POLL_INTERVAL_MS);
  private readonly storage = inject(DOCUMENT).defaultView?.localStorage ?? null;
  private readonly userId = inject(CURRENT_USER_ID);
  private readonly baseUrl = `${environment.apiBaseUrl}/api/uploads`;

  private readonly _uploads = signal<ChatUpload[]>([]);
  private readonly _announcement = signal<string>('');
  private readonly _refreshFailed = signal<boolean>(false);
  /** The folder as last read from the index status; null while unknown. */
  private readonly _folderPath = signal<string | null>(null);
  /** Keys confirmed on this page: they hold when storage is blocked. */
  private readonly _confirmedHere = signal<ReadonlySet<string>>(new Set());
  /** The confirmation's key for this user and folder; null while either is unknown. */
  private readonly confirmKey = computed<string | null>(() => {
    const user = this.userId();
    const path = this._folderPath();
    return user && path ? sharedUploadConfirmedKey(user, path) : null;
  });

  private seq = 0;
  /** The call of each upload in flight, by chip key. */
  private readonly calls = new Map<number, Subscription>();
  /** The upload id each chip waits for, by chip key. */
  private readonly ids = new Map<number, string>();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private polling = false;
  private destroyed = false;

  readonly uploads = this._uploads.asReadonly();
  /** The text for the page's polite live region. */
  readonly announcement = this._announcement.asReadonly();
  /** A status refresh failed; polling goes on. */
  readonly refreshFailed = this._refreshFailed.asReadonly();
  /**
   * The one-time confirmation was given in this browser by this user for this folder. False
   * while the user or the folder is unknown, so the page asks (and names what it knows).
   */
  readonly confirmed = computed<boolean>(() => {
    const key = this.confirmKey();
    return key !== null && (this._confirmedHere().has(key) || this.readConfirmed(key));
  });

  /** The menu offers "Add to shared documents" (an administrator with a writable folder). */
  readonly offered = computed<boolean>(
    () => this.capabilities.capabilities().uploads?.autoTarget === 'documents-folder',
  );
  /** Value of the file input's `accept`: the project file types apply to every target. */
  readonly accept = computed<string>(() => acceptAttribute(this.limits().allowedExtensions));

  private readonly limits = computed(() => uploadLimits(this.capabilities.capabilities().projects));

  constructor() {
    // Read the folder once the upload is offered: `confirmed` needs it before the click.
    let folderRead = false;
    effect(() => {
      if (this.offered() && !folderRead) {
        folderRead = true;
        untracked(() => void this.folder());
      }
    });
    inject(DestroyRef).onDestroy(() => {
      this.destroyed = true;
      for (const call of this.calls.values()) {
        call.unsubscribe();
      }
      this.calls.clear();
      if (this.timer !== null) {
        clearTimeout(this.timer);
        this.timer = null;
      }
    });
  }

  /**
   * The folder files go to, for the confirmation; null when the index status cannot be read.
   * Also the folder `confirmed` and `confirm` go by from now on.
   */
  async folder(): Promise<SharedFolder> {
    let path: string | null = null;
    try {
      const res = await this.indexStatus.status();
      const value = res.status?.uploadsFolder;
      path = typeof value === 'string' && value.length > 0 ? value : null;
    } catch {
      path = null;
    }
    if (!this.destroyed) {
      this._folderPath.set(path);
    }
    return path === null ? null : { path };
  }

  /**
   * Remembers the confirmation for this user and folder in this browser (and for this page when
   * storage is blocked). With the user or the folder unknown nothing is remembered: the page
   * asks again next time.
   */
  confirm(): void {
    const key = this.confirmKey();
    if (key === null) {
      return;
    }
    this._confirmedHere.update((keys) => new Set(keys).add(key));
    try {
      this.storage?.setItem(key, '1');
    } catch {
      // Storage blocked: the confirmation holds for this page only.
    }
  }

  /** Adds `file` to the shared documents folder; a refused file shows as a failed chip. */
  add(file: File): void {
    if (!this.offered()) {
      return;
    }
    const key = ++this.seq;
    const base: ChatUpload = {
      key,
      name: file.name,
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
      shared: true,
      run: null,
    };
    const problem = checkProjectFile(file, this.limits());
    if (problem) {
      this._uploads.update((all) => [
        ...all,
        { ...base, phase: 'failed', percent: null, reason: problem, retryable: false },
      ]);
      return;
    }
    this._uploads.update((all) => [...all, base]);
    this.start(key);
  }

  /** Sends a failed file again. */
  retry(key: number): void {
    const item = this.find(key);
    if (item?.phase === 'failed' && item.retryable) {
      this.start(key);
    }
  }

  /** Takes the chip away (the file stays in the folder); an upload being sent is cancelled. */
  remove(key: number): void {
    this.calls.get(key)?.unsubscribe();
    this.calls.delete(key);
    this.ids.delete(key);
    this._uploads.update((all) => all.filter((u) => u.key !== key));
  }

  private start(key: number): void {
    const item = this.find(key);
    if (!item) {
      return;
    }
    this.calls.get(key)?.unsubscribe();
    this.ids.delete(key);
    this.patch(key, { phase: 'uploading', percent: 0, reason: null, run: null });
    this.announce('chat.upload.announce.sharedStarted', { name: item.name });
    const form = new FormData();
    form.append(PROJECT_UPLOAD_FIELD, item.file, item.file.name);
    const call = new Subscription();
    this.calls.set(key, call);
    const sending = this.http
      .post<CreateUploadResponse>(this.baseUrl, form, { observe: 'events', reportProgress: true })
      .subscribe({
        next: (event) => {
          if (!this.find(key)) {
            return;
          }
          if (event.type === HttpEventType.UploadProgress) {
            const percent = event.total
              ? Math.min(100, Math.round((event.loaded / event.total) * 100))
              : null;
            this.patch(key, { percent });
          } else if (event.type === HttpEventType.Response) {
            const upload = event.body?.upload;
            if (!upload) {
              this.fail(key, i18nText('errors.unknown'), true);
              return;
            }
            this.ids.set(key, upload.id);
            this.apply(key, upload, null);
          }
        },
        error: (err: unknown) => {
          if (this.find(key)) {
            // A refusal (type, size, rights, folder) does not change by sending again.
            const retryable =
              !(err instanceof HttpErrorResponse) || err.status === 0 || err.status >= 500;
            this.fail(key, projectErrorText(err), retryable);
          }
          this.calls.delete(key);
        },
        complete: () => {
          if (this.calls.get(key) === call) {
            this.calls.delete(key);
          }
        },
      });
    call.add(sending);
  }

  /** Takes an upload's status into its chip, and keeps polling while it still changes. */
  private apply(key: number, upload: Upload, index: GetUploadResponse['index'] | null): void {
    const run =
      index && typeof index.filesDone === 'number' && typeof index.filesTotal === 'number'
        ? { done: index.filesDone, total: index.filesTotal }
        : null;
    switch (upload.status) {
      case 'failed':
        this.fail(
          key,
          isProjectDocumentErrorCode(upload.errorCode)
            ? i18nText(`projects.document.error.${upload.errorCode}`)
            : i18nText('errors.unknown'),
          false,
        );
        return;
      case 'ready': {
        const before = this.find(key)?.phase;
        this.patch(key, { phase: 'ready', percent: null, run: null });
        if (before !== 'ready') {
          this.announce('chat.upload.announce.sharedReady', { name: this.find(key)?.name ?? '' });
        }
        return;
      }
      case 'waiting':
        this.patch(key, { phase: 'waiting', percent: null, run: null });
        break;
      case 'indexing':
        this.patch(key, { phase: 'indexing', percent: null, run });
        break;
      default:
        this.patch(key, { phase: 'reading', percent: null, run: null });
    }
    this.schedule();
  }

  private schedule(): void {
    if (this.destroyed || this.timer !== null || this.polling || this.pending().length === 0) {
      return;
    }
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.poll();
    }, this.interval);
  }

  private async poll(): Promise<void> {
    this.polling = true;
    let failed = false;
    try {
      for (const item of this.pending()) {
        const id = this.ids.get(item.key);
        if (!id) {
          continue;
        }
        try {
          const res = await new Promise<GetUploadResponse>((resolve, reject) => {
            const sub = this.http
              .get<GetUploadResponse>(`${this.baseUrl}/${encodeURIComponent(id)}`)
              .subscribe({ next: resolve, error: reject });
            this.calls.set(item.key, sub);
          });
          this.calls.delete(item.key);
          if (!this.destroyed && this.find(item.key)) {
            this.apply(item.key, res.upload, res.index ?? null);
          }
        } catch (err) {
          this.calls.delete(item.key);
          if (err instanceof HttpErrorResponse && bodyCode(err.error) === 'upload_not_found') {
            this.fail(item.key, errorText(err), false);
          } else {
            failed = true;
          }
        }
      }
    } finally {
      this.polling = false;
    }
    this._refreshFailed.set(failed);
    this.schedule();
  }

  /** The chips that wait for the index run. */
  private pending(): ChatUpload[] {
    return this._uploads().filter(
      (u) =>
        this.ids.has(u.key) &&
        (u.phase === 'waiting' || u.phase === 'reading' || u.phase === 'indexing'),
    );
  }

  private fail(key: number, reason: I18nText, retryable: boolean): void {
    this.patch(key, { phase: 'failed', percent: null, reason, retryable, run: null });
  }

  private find(key: number): ChatUpload | undefined {
    return this._uploads().find((u) => u.key === key);
  }

  private patch(key: number, change: Partial<ChatUpload>): void {
    this._uploads.update((all) => all.map((u) => (u.key === key ? { ...u, ...change } : u)));
  }

  private readConfirmed(key: string): boolean {
    try {
      return this.storage?.getItem(key) === '1';
    } catch {
      return false;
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
