/**
 * ProjectDetailPageComponent — /projects/:id: one project and its documents.
 *
 * Upload: a file picker and a drop zone (several files at once, sent one
 * after the other as multipart in field PROJECT_UPLOAD_FIELD). Each file is
 * checked first against the limits of `capabilities.projects` (type, empty,
 * size); the gateway checks again, and every refusal shows the text for its
 * code (`errors.api.project_*`) next to the file's name until dismissed.
 *
 * Duplicates (#314): a file whose content the project already holds is not
 * added again; the page says so, with the date the earlier copy was added. A
 * file with the name of a document but other content (409
 * `project_document_name_conflict`, with the ids of those documents) asks:
 * replace the old one(s) (suggested; the question says how many) or keep
 * both, and sends the file again with that choice and, for replace, exactly
 * the ids it showed. An old document the gateway could not delete
 * (`notReplacedDocumentIds`) stays, and the page says so. After a replace
 * that failed, the list is loaded again: some old documents may be gone.
 *
 * Documents: name, type, size and a status badge (a word, never colour
 * alone). While any document is `queued`, `parsing` or `indexing`
 * (PROJECT_DOCUMENT_PENDING_STATUSES) the page polls GET /api/projects/:pid
 * every PROJECT_POLL_INTERVAL_MS and stops when none is, or when the page
 * goes. A failed document says why in plain words (`projects.document.error.*`,
 * one text per PROJECT_DOCUMENT_ERROR_CODES value). A document that becomes
 * ready or failed is announced to screen readers. Delete asks first.
 *
 * A poll result that started before the page itself changed the documents
 * (an upload, a delete) is dropped, so a new row never flickers away.
 */

import {
  Component,
  DestroyRef,
  ElementRef,
  InjectionToken,
  Injector,
  afterNextRender,
  computed,
  effect,
  inject,
  signal,
  untracked,
  viewChild,
} from '@angular/core';
import { HttpErrorResponse } from '@angular/common/http';
import { toSignal } from '@angular/core/rxjs-interop';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import {
  type Project,
  type ProjectDocument,
  type ProjectNameConflictChoice,
  type UploadProjectDocumentResponse,
  isProjectDocumentNameConflictBody,
} from '@polder-ai/shared-types';
import { firstValueFrom, map } from 'rxjs';

import { ConfirmDialogComponent } from '../../components/confirm-dialog.component';
import { bodyCode } from '../../i18n/error-texts';
import { type I18nText } from '../../i18n/i18n-text';
import { I18nTextPipe, translateText } from '../../i18n/i18n-text.pipe';
import { LanguageService } from '../../i18n/language.service';
import { CapabilitiesService } from '../../services/capabilities.service';
import { ProjectsService } from '../../services/projects.service';
import {
  acceptAttribute,
  checkProjectFile,
  documentErrorText,
  formatBytes,
  hasPendingDocuments,
  isPendingStatus,
  projectErrorText,
  statusText,
  uploadLimits,
} from '../../services/projects.util';

/** How often the page asks for the documents' status while one is still being processed. */
export const PROJECT_POLL_INTERVAL_MS = new InjectionToken<number>('PROJECT_POLL_INTERVAL_MS', {
  providedIn: 'root',
  factory: () => 2000,
});

/**
 * A file on its way, one that was refused, one that was already there, one
 * whose name is taken and that waits for the user's choice, or one that was
 * added while an old document it replaces stayed; shown until it is done or
 * dismissed.
 */
interface UploadItem {
  key: number;
  name: string;
  state: 'uploading' | 'failed' | 'duplicate' | 'conflict' | 'notReplaced';
  reason: I18nText | null;
  /** `duplicate`: the document that already holds this content. */
  existing?: ProjectDocument;
  /** `conflict`: the file, kept until the user chooses. */
  file?: File;
  /** `conflict`: the ids of the documents with that name, as the gateway listed them. */
  conflictIds?: string[];
  /** `notReplaced`: how many old documents could not be deleted. */
  notReplaced?: number;
}

@Component({
  selector: 'pl-project-detail',
  imports: [RouterLink, TranslocoPipe, I18nTextPipe, ConfirmDialogComponent],
  template: `
    <div class="page">
      <a class="back" routerLink="/projects" data-testid="project-back">
        &larr; {{ 'projects.detail.backToList' | transloco }}
      </a>

      @if (loadError(); as message) {
        <div class="banner banner-error" role="alert" data-testid="project-error">
          {{ message | plText }}
        </div>
      }

      @if (project(); as p) {
        <h1 #heading tabindex="-1" data-testid="project-name">{{ p.name }}</h1>
        <p class="summary">
          {{
            'projects.detail.summary'
              | transloco: { count: p.documentCount, size: size(p.totalBytes) }
          }}
        </p>

        @if (pollFailed()) {
          <div class="banner banner-warn" role="status" data-testid="project-poll-failed">
            {{ 'projects.detail.refreshFailed' | transloco }}
          </div>
        }

        <section
          class="upload"
          [class.upload-dragover]="dragOver()"
          data-testid="project-upload"
          (dragenter)="onDragEnter($event)"
          (dragover)="onDragOver($event)"
          (dragleave)="onDragLeave($event)"
          (drop)="onDrop($event)"
        >
          <h2>{{ 'projects.detail.upload.heading' | transloco }}</h2>
          <p class="hint">
            {{
              'projects.detail.upload.hint'
                | transloco: { types: types(), maxMb: limits().maxFileSizeMb }
            }}
          </p>
          <button
            type="button"
            class="pl-btn pl-btn--primary"
            data-testid="project-choose"
            (click)="chooseFiles()"
          >
            {{ 'projects.detail.upload.choose' | transloco }}
          </button>
          <!-- Opened by the button above, so it stays out of the tab order. -->
          <input
            #fileInput
            type="file"
            multiple
            class="visually-hidden"
            tabindex="-1"
            data-testid="project-file-input"
            [attr.accept]="accept()"
            [attr.aria-label]="'projects.detail.upload.fileInput' | transloco"
            (change)="onFileChange($event)"
          />
          @if (dragOver()) {
            <div class="drop-overlay" aria-hidden="true">
              {{ 'projects.detail.upload.dropOverlay' | transloco }}
            </div>
          }
        </section>

        @if (uploads().length > 0) {
          <ul class="uploads" data-testid="project-uploads">
            @for (u of uploads(); track u.key) {
              <li class="upload-item" [class.upload-failed]="u.state === 'failed'">
                @if (u.state === 'uploading') {
                  <span role="status">{{
                    'projects.detail.upload.uploading' | transloco: { name: u.name }
                  }}</span>
                } @else if (u.state === 'duplicate') {
                  <span role="status" data-testid="upload-duplicate">{{ duplicateText(u) }}</span>
                  <button
                    type="button"
                    class="pl-btn pl-btn--sm"
                    [attr.aria-label]="
                      'projects.detail.upload.dismissLabel' | transloco: { name: u.name }
                    "
                    (click)="dismissUpload(u.key)"
                  >
                    {{ 'projects.detail.upload.dismiss' | transloco }}
                  </button>
                } @else if (u.state === 'notReplaced') {
                  <span role="alert" data-testid="upload-not-replaced">{{
                    ((u.notReplaced ?? 0) > 1
                      ? 'projects.detail.upload.notReplacedMany'
                      : 'projects.detail.upload.notReplaced'
                    ) | transloco: { name: u.name, count: u.notReplaced }
                  }}</span>
                  <button
                    type="button"
                    class="pl-btn pl-btn--sm"
                    [attr.aria-label]="
                      'projects.detail.upload.dismissLabel' | transloco: { name: u.name }
                    "
                    (click)="dismissUpload(u.key)"
                  >
                    {{ 'projects.detail.upload.dismiss' | transloco }}
                  </button>
                } @else if (u.state === 'conflict') {
                  <span
                    role="alert"
                    data-testid="upload-conflict"
                    [id]="'upload-conflict-' + u.key"
                    >{{
                      (manyConflicts(u)
                        ? 'projects.detail.upload.conflictMany'
                        : 'projects.detail.upload.conflict'
                      ) | transloco: { name: u.name, count: u.conflictIds?.length }
                    }}</span
                  >
                  <span
                    class="choices"
                    role="group"
                    [attr.aria-labelledby]="'upload-conflict-' + u.key"
                  >
                    <button
                      type="button"
                      class="pl-btn pl-btn--sm pl-btn--primary"
                      data-testid="upload-replace"
                      (click)="resolveConflict(u.key, 'replace')"
                    >
                      {{ 'projects.detail.upload.replace' | transloco }}
                    </button>
                    <button
                      type="button"
                      class="pl-btn pl-btn--sm"
                      data-testid="upload-keep-both"
                      (click)="resolveConflict(u.key, 'keep')"
                    >
                      {{
                        (manyConflicts(u)
                          ? 'projects.detail.upload.keepAll'
                          : 'projects.detail.upload.keepBoth'
                        ) | transloco
                      }}
                    </button>
                    <button
                      type="button"
                      class="pl-btn pl-btn--sm"
                      data-testid="upload-cancel"
                      [attr.aria-label]="
                        'projects.detail.upload.cancelLabel' | transloco: { name: u.name }
                      "
                      (click)="dismissUpload(u.key)"
                    >
                      {{ 'projects.detail.upload.cancel' | transloco }}
                    </button>
                  </span>
                } @else {
                  <span role="alert" data-testid="upload-failed">{{
                    'projects.detail.upload.failed'
                      | transloco: { name: u.name, reason: reasonText(u) }
                  }}</span>
                  <button
                    type="button"
                    class="pl-btn pl-btn--sm"
                    [attr.aria-label]="
                      'projects.detail.upload.dismissLabel' | transloco: { name: u.name }
                    "
                    (click)="dismissUpload(u.key)"
                  >
                    {{ 'projects.detail.upload.dismiss' | transloco }}
                  </button>
                }
              </li>
            }
          </ul>
        }

        <h2 class="docs-heading">{{ 'projects.detail.documents.heading' | transloco }}</h2>
        @if (documents().length === 0) {
          <p class="muted" data-testid="documents-empty">
            {{ 'projects.detail.documents.empty' | transloco }}
          </p>
        } @else {
          <ul class="docs" [attr.aria-label]="'projects.detail.documents.list' | transloco">
            @for (d of documents(); track d.id) {
              <li class="doc" [attr.data-testid]="'document-' + d.id">
                <div class="doc-main">
                  <span class="doc-name">{{ d.name }}</span>
                  <span class="doc-meta">
                    {{
                      'projects.detail.documents.meta'
                        | transloco: { type: d.extension.toUpperCase(), size: size(d.sizeBytes) }
                    }}
                  </span>
                  @if (failure(d); as reason) {
                    <span class="doc-error" data-testid="document-error">{{
                      reason | plText
                    }}</span>
                  }
                </div>
                <span class="badge" [attr.data-status]="d.status" data-testid="document-status">
                  <span class="badge-dot" aria-hidden="true"></span>{{ status(d) | plText }}
                </span>
                <button
                  type="button"
                  class="pl-btn pl-btn--danger"
                  data-testid="document-delete"
                  [attr.aria-label]="
                    'projects.detail.documents.deleteLabel' | transloco: { name: d.name }
                  "
                  [disabled]="busyDocumentId() === d.id"
                  (click)="askDelete(d)"
                >
                  {{ 'projects.detail.documents.delete' | transloco }}
                </button>
              </li>
            }
          </ul>
        }
        @if (actionError(); as message) {
          <div class="banner banner-error" role="alert" data-testid="project-action-error">
            {{ message | plText }}
          </div>
        }
      } @else if (!loadError()) {
        <p class="muted" data-testid="project-loading">
          {{ 'projects.detail.loading' | transloco }}
        </p>
      }

      <span class="visually-hidden" aria-live="polite" data-testid="project-live">{{
        announcement()
      }}</span>

      <pl-confirm-dialog
        [open]="deleteTarget() !== null"
        [title]="'projects.detail.documents.deleteTitle' | transloco"
        [message]="deleteMessage()"
        [confirmLabel]="'projects.detail.documents.deleteConfirm' | transloco"
        [danger]="true"
        (confirm)="confirmDelete()"
        (cancel)="deleteTarget.set(null)"
      />
    </div>
  `,
  styles: [
    `
      .page {
        max-width: 860px;
        margin: 0 auto;
      }
      .back {
        display: inline-block;
        margin-bottom: 10px;
        font-size: 0.84rem;
      }
      h1 {
        font-size: 1.2rem;
        margin: 0 0 4px;
        overflow-wrap: anywhere;
      }
      h1:focus {
        outline: none;
      }
      h2 {
        font-size: 1rem;
        margin: 0 0 6px;
      }
      .docs-heading {
        margin-top: 22px;
      }
      .summary,
      .hint,
      .muted {
        color: var(--pl-fg-muted);
        font-size: 0.86rem;
        line-height: 1.45;
        margin: 0 0 12px;
      }
      .upload {
        position: relative;
        padding: 14px 16px;
        border: 1px dashed var(--pl-border);
        border-radius: 10px;
        background: var(--pl-bg-muted);
      }
      .upload-dragover {
        border-color: var(--pl-accent);
      }
      .drop-overlay {
        position: absolute;
        inset: 0;
        display: flex;
        align-items: center;
        justify-content: center;
        border-radius: 10px;
        background: color-mix(in srgb, var(--pl-bg) 88%, transparent);
        color: var(--pl-fg);
        font-weight: 600;
        pointer-events: none;
      }
      .uploads {
        list-style: none;
        margin: 10px 0 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 6px;
      }
      .upload-item {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        align-items: center;
        font-size: 0.84rem;
        padding: 6px 10px;
        border: 1px solid var(--pl-border);
        border-radius: 6px;
        overflow-wrap: anywhere;
      }
      .choices {
        display: inline-flex;
        flex-wrap: wrap;
        gap: 6px;
      }
      .upload-failed {
        color: var(--pl-danger);
        border-color: color-mix(in srgb, var(--pl-danger) 50%, var(--pl-border));
      }
      .banner {
        padding: 8px 12px;
        border-radius: 6px;
        font-size: 0.84rem;
        margin: 0 0 14px;
      }
      .banner-error {
        background: color-mix(in srgb, var(--pl-danger) 10%, transparent);
        color: var(--pl-danger);
      }
      .banner-warn {
        background: var(--pl-bg-muted);
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
      }
      .docs {
        list-style: none;
        margin: 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 8px;
      }
      .doc {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 8px 14px;
        padding: 10px 12px;
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        background: var(--pl-bg-muted);
      }
      .doc-main {
        display: flex;
        flex-direction: column;
        gap: 2px;
        flex: 1 1 240px;
        min-width: 0;
      }
      .doc-name {
        font-weight: 600;
        overflow-wrap: anywhere;
      }
      .doc-meta {
        font-size: 0.8rem;
        color: var(--pl-fg-muted);
      }
      .doc-error {
        font-size: 0.82rem;
        line-height: 1.4;
        color: var(--pl-danger);
      }
      .badge {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        padding: 2px 10px;
        border-radius: 999px;
        border: 1px solid var(--pl-border);
        background: var(--pl-bg);
        color: var(--pl-fg-muted);
        font-size: 0.76rem;
        font-weight: 600;
        white-space: nowrap;
      }
      .badge-dot {
        width: 8px;
        height: 8px;
        border-radius: 50%;
        background: currentColor;
      }
      .badge[data-status='queued'] .badge-dot,
      .badge[data-status='parsing'] .badge-dot,
      .badge[data-status='indexing'] .badge-dot {
        animation: pl-badge-pulse 1.2s ease-in-out infinite;
      }
      .badge[data-status='ready'] {
        color: var(--pl-success);
        border-color: var(--pl-success);
      }
      .badge[data-status='failed'] {
        color: var(--pl-danger);
        border-color: var(--pl-danger);
      }
      @keyframes pl-badge-pulse {
        50% {
          opacity: 0.3;
        }
      }
      @media (prefers-reduced-motion: reduce) {
        .badge .badge-dot {
          animation: none;
        }
      }
      .visually-hidden {
        position: absolute;
        width: 1px;
        height: 1px;
        padding: 0;
        margin: -1px;
        overflow: hidden;
        clip: rect(0, 0, 0, 0);
        white-space: nowrap;
        border: 0;
      }
    `,
  ],
})
export class ProjectDetailPageComponent {
  private readonly projects = inject(ProjectsService);
  private readonly capabilities = inject(CapabilitiesService);
  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);
  private readonly injector = inject(Injector);
  private readonly pollMs = inject(PROJECT_POLL_INTERVAL_MS);
  private readonly fileInput = viewChild<ElementRef<HTMLInputElement>>('fileInput');
  private readonly heading = viewChild<ElementRef<HTMLElement>>('heading');

  private readonly id = toSignal(
    inject(ActivatedRoute).paramMap.pipe(map((params) => params.get('id') ?? '')),
    { initialValue: '' },
  );

  protected readonly project = signal<Project | null>(null);
  protected readonly documents = signal<ProjectDocument[]>([]);
  /** The page could not load the project (not found, gateway error). */
  protected readonly loadError = signal<I18nText | null>(null);
  /** A delete failed. */
  protected readonly actionError = signal<I18nText | null>(null);
  /** The last status refresh failed; polling goes on. */
  protected readonly pollFailed = signal<boolean>(false);
  protected readonly uploads = signal<UploadItem[]>([]);
  protected readonly dragOver = signal<boolean>(false);
  protected readonly deleteTarget = signal<ProjectDocument | null>(null);
  protected readonly busyDocumentId = signal<string | null>(null);
  protected readonly announcement = signal<string>('');

  protected readonly limits = computed(() =>
    uploadLimits(this.capabilities.capabilities().projects),
  );
  protected readonly accept = computed(() => acceptAttribute(this.limits().allowedExtensions));
  protected readonly types = computed(() => this.limits().allowedExtensions.join(', '));
  protected readonly deleteMessage = computed<string>(() => {
    const target = this.deleteTarget();
    this.language.lang();
    return target
      ? this.i18n.translate('projects.detail.documents.deleteMessage', { name: target.name })
      : '';
  });

  private pollTimer: ReturnType<typeof setTimeout> | null = null;
  private destroyed = false;
  /** Bumped by every change the page makes itself; a poll started before it is stale. */
  private version = 0;
  private uploadSeq = 0;
  /** Uploads run one after the other. */
  private uploadChain: Promise<void> = Promise.resolve();
  /** Last seen status per document, to announce the ones that finish. */
  private seenStatus = new Map<string, ProjectDocument['status']>();

  constructor() {
    inject(DestroyRef).onDestroy(() => {
      this.destroyed = true;
      this.stopPolling();
    });
    effect(() => {
      const id = this.id();
      untracked(() => void this.load(id));
    });
  }

  protected size(bytes: number): string {
    return formatBytes(bytes);
  }

  protected status(d: ProjectDocument): I18nText {
    return statusText(d.status);
  }

  protected failure(d: ProjectDocument): I18nText | null {
    return documentErrorText(d);
  }

  protected reasonText(item: UploadItem): string {
    this.language.lang();
    return item.reason ? translateText(this.i18n, item.reason) : '';
  }

  /** "<name> is already in this project (added <date>)", naming the earlier copy when its name differs. */
  protected duplicateText(item: UploadItem): string {
    const lang = this.language.lang();
    const existing = item.existing;
    if (!existing) {
      return '';
    }
    const date = new Intl.DateTimeFormat(lang, { dateStyle: 'medium', timeStyle: 'short' }).format(
      existing.createdAt,
    );
    return existing.name === item.name
      ? this.i18n.translate('projects.detail.upload.duplicate', { name: item.name, date })
      : this.i18n.translate('projects.detail.upload.duplicateAs', {
          name: item.name,
          existing: existing.name,
          date,
        });
  }

  /** True when the name conflict is with more than one document. */
  protected manyConflicts(item: UploadItem): boolean {
    return (item.conflictIds?.length ?? 0) > 1;
  }

  // ------------------------------------------------------------- loading

  private async load(id: string): Promise<void> {
    this.stopPolling();
    this.project.set(null);
    this.documents.set([]);
    this.seenStatus = new Map();
    this.loadError.set(null);
    this.actionError.set(null);
    if (!id) {
      return;
    }
    try {
      const detail = await firstValueFrom(this.projects.detail(id));
      if (this.destroyed || this.id() !== id) {
        return;
      }
      this.apply(detail.project, detail.documents, false);
      this.schedulePoll();
    } catch (err) {
      if (!this.destroyed && this.id() === id) {
        this.loadError.set(projectErrorText(err));
      }
    }
  }

  /** Takes a server answer into the page; `announce` says which documents just finished. */
  private apply(project: Project, documents: ProjectDocument[], announce: boolean): void {
    if (announce) {
      for (const d of documents) {
        const before = this.seenStatus.get(d.id);
        if (before && isPendingStatus(before) && !isPendingStatus(d.status)) {
          this.announce(d);
        }
      }
    }
    this.seenStatus = new Map(documents.map((d) => [d.id, d.status] as const));
    this.project.set(project);
    this.documents.set(documents);
  }

  private announce(d: ProjectDocument): void {
    this.announcement.set(
      this.i18n.translate('projects.detail.documents.announce', {
        name: d.name,
        status: translateText(this.i18n, statusText(d.status)),
      }),
    );
  }

  // ------------------------------------------------------------- polling

  private schedulePoll(): void {
    this.stopPolling();
    if (this.destroyed || !hasPendingDocuments(this.documents())) {
      return;
    }
    this.pollTimer = setTimeout(() => void this.poll(), this.pollMs);
  }

  private stopPolling(): void {
    if (this.pollTimer !== null) {
      clearTimeout(this.pollTimer);
      this.pollTimer = null;
    }
  }

  private async poll(): Promise<void> {
    this.pollTimer = null;
    const id = this.id();
    const started = this.version;
    try {
      const detail = await firstValueFrom(this.projects.detail(id));
      if (this.destroyed || this.id() !== id) {
        return;
      }
      this.pollFailed.set(false);
      if (this.version === started) {
        this.apply(detail.project, detail.documents, true);
      }
    } catch (err) {
      if (this.destroyed || this.id() !== id) {
        return;
      }
      if (err instanceof HttpErrorResponse && bodyCode(err.error) === 'project_not_found') {
        // The project is gone: nothing left to poll.
        this.project.set(null);
        this.documents.set([]);
        this.loadError.set(projectErrorText(err));
        return;
      }
      this.pollFailed.set(true);
    }
    this.schedulePoll();
  }

  // -------------------------------------------------------------- upload

  protected chooseFiles(): void {
    const input = this.fileInput()?.nativeElement;
    if (!input) {
      return;
    }
    // Reset so picking the same file again still fires `change`.
    input.value = '';
    input.click();
  }

  protected onFileChange(event: Event): void {
    const input = event.target as HTMLInputElement;
    this.addFiles(Array.from(input.files ?? []));
    input.value = '';
  }

  protected onDragEnter(event: DragEvent): void {
    if (this.hasFiles(event)) {
      event.preventDefault();
      this.dragOver.set(true);
    }
  }

  protected onDragOver(event: DragEvent): void {
    if (!this.hasFiles(event)) {
      return;
    }
    event.preventDefault();
    if (event.dataTransfer) {
      event.dataTransfer.dropEffect = 'copy';
    }
    if (!this.dragOver()) {
      this.dragOver.set(true);
    }
  }

  protected onDragLeave(event: DragEvent): void {
    // Only clear when leaving the zone itself (not hopping between its
    // children). `relatedTarget` is null when leaving the window.
    const related = event.relatedTarget as Node | null;
    const zone = event.currentTarget as HTMLElement;
    if (related && zone.contains(related)) {
      return;
    }
    this.dragOver.set(false);
  }

  protected onDrop(event: DragEvent): void {
    event.preventDefault();
    this.dragOver.set(false);
    this.addFiles(Array.from(event.dataTransfer?.files ?? []));
  }

  protected dismissUpload(key: number): void {
    this.uploads.update((all) => all.filter((u) => u.key !== key));
  }

  /** Sends a file whose name is taken again, with the user's choice. */
  protected resolveConflict(key: number, choice: ProjectNameConflictChoice): void {
    const item = this.uploads().find((u) => u.key === key);
    if (!item || item.state !== 'conflict' || !item.file) {
      return;
    }
    const file = item.file;
    const replaceIds = choice === 'replace' ? (item.conflictIds ?? []) : [];
    const id = this.id();
    this.uploads.update((all) =>
      all.map((u) => (u.key === key ? { key, name: u.name, state: 'uploading', reason: null } : u)),
    );
    this.uploadChain = this.uploadChain.then(() =>
      this.uploadOne(id, key, file, choice, replaceIds),
    );
  }

  /** Checks each file, then sends the ones that pass, one after the other. */
  private addFiles(files: File[]): void {
    const id = this.id();
    const limits = this.limits();
    for (const file of files) {
      const key = ++this.uploadSeq;
      const problem = checkProjectFile(file, limits);
      if (problem) {
        this.uploads.update((all) => [
          ...all,
          { key, name: file.name, state: 'failed', reason: problem },
        ]);
        continue;
      }
      this.uploads.update((all) => [
        ...all,
        { key, name: file.name, state: 'uploading', reason: null },
      ]);
      this.uploadChain = this.uploadChain.then(() => this.uploadOne(id, key, file));
    }
  }

  private async uploadOne(
    id: string,
    key: number,
    file: File,
    choice?: ProjectNameConflictChoice,
    replaceIds: readonly string[] = [],
  ): Promise<void> {
    if (this.destroyed || this.id() !== id) {
      return;
    }
    try {
      const res = await firstValueFrom(this.projects.upload(id, file, choice, replaceIds));
      if (this.destroyed || this.id() !== id) {
        return;
      }
      this.version++;
      this.project.set(res.project);
      this.takeUpload(res);
      const notReplaced = res.notReplacedDocumentIds?.length ?? 0;
      if (notReplaced > 0) {
        this.uploads.update((all) =>
          all.map((u) =>
            u.key === key
              ? { key, name: u.name, state: 'notReplaced', reason: null, notReplaced }
              : u,
          ),
        );
      } else if (res.outcome === 'duplicate') {
        this.uploads.update((all) =>
          all.map((u) =>
            u.key === key ? { ...u, state: 'duplicate', reason: null, existing: res.document } : u,
          ),
        );
      } else {
        this.uploads.update((all) => all.filter((u) => u.key !== key));
      }
      this.schedulePoll();
    } catch (err) {
      if (this.destroyed) {
        return;
      }
      const conflict =
        err instanceof HttpErrorResponse &&
        bodyCode(err.error) === 'project_document_name_conflict';
      const conflictIds =
        err instanceof HttpErrorResponse && isProjectDocumentNameConflictBody(err.error)
          ? (err.error.conflictingDocumentIds ?? [])
          : [];
      this.uploads.update((all) =>
        all.map((u) =>
          u.key !== key
            ? u
            : conflict
              ? { ...u, state: 'conflict', reason: null, file, conflictIds }
              : { ...u, state: 'failed', reason: projectErrorText(err) },
        ),
      );
      if (choice === 'replace' && this.id() === id) {
        // Some old documents may be gone, or others came: show the list as it is now.
        this.stopPolling();
        void this.poll();
      }
    }
  }

  /** Takes an upload's answer into the list: the replaced documents go, a duplicate stays in place. */
  private takeUpload(res: UploadProjectDocumentResponse): void {
    const gone = new Set(res.replacedDocumentIds ?? []);
    for (const id of gone) {
      this.seenStatus.delete(id);
    }
    this.documents.update((all) => {
      const kept = all.filter((d) => !gone.has(d.id));
      if (res.outcome === 'duplicate' && kept.some((d) => d.id === res.document.id)) {
        return kept.map((d) => (d.id === res.document.id ? res.document : d));
      }
      return [...kept.filter((d) => d.id !== res.document.id), res.document];
    });
    this.seenStatus.set(res.document.id, res.document.status);
  }

  private hasFiles(event: DragEvent): boolean {
    const types = event.dataTransfer?.types;
    return !!types && Array.from(types).includes('Files');
  }

  // -------------------------------------------------------------- delete

  protected askDelete(doc: ProjectDocument): void {
    this.deleteTarget.set(doc);
  }

  protected async confirmDelete(): Promise<void> {
    const target = this.deleteTarget();
    this.deleteTarget.set(null);
    const id = this.id();
    if (!target) {
      return;
    }
    this.busyDocumentId.set(target.id);
    this.actionError.set(null);
    try {
      const res = await firstValueFrom(this.projects.removeDocument(id, target.id));
      if (this.destroyed || this.id() !== id) {
        return;
      }
      this.version++;
      this.project.set(res.project);
      this.documents.update((all) => all.filter((d) => d.id !== target.id));
      this.seenStatus.delete(target.id);
      this.schedulePoll();
      // The row is gone, and so is the control that had focus.
      afterNextRender(() => this.heading()?.nativeElement.focus(), { injector: this.injector });
    } catch (err) {
      if (!this.destroyed) {
        this.actionError.set(projectErrorText(err));
      }
    } finally {
      this.busyDocumentId.set(null);
    }
  }
}
