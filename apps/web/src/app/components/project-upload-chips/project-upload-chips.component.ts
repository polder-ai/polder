/**
 * pl-project-upload-chips: the files the user added to a project from the
 * composer, one chip each, above the box.
 *
 * Presentational: the list and its state belong to ChatProjectUploads (or
 * ChatSharedUploads). A chip says where the file is on its way to being ready
 * to ask about, in words (never colour alone): "Uploading 45%" with a thin
 * progress bar, "Reading…", "Indexing…", "Ready to ask" with a check, or
 * "Already in this project" for a file the project held already. A file for
 * the shared documents folder (ADR 0020) also shows "Waiting for the next
 * index run", and "Indexing… 3 of 10 files" while the index run counts files.
 * A failure shows "Failed: <reason>" as an alert with Try again (when sending again can help) and Remove. A name the
 * project already holds asks to replace or keep both, with the texts of the
 * project page. With `chatFiles` (the files of this chat, #413) the texts say
 * "this chat" instead of the project, and removing a chip says it deletes the
 * file. The chips themselves are not live regions: the page announces
 * the milestones in its one polite region, and only failures and questions are
 * alerts.
 */

import { Component, input, output } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { ProjectNameConflictChoice } from '@polder-ai/shared-types';

import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import type { ChatUpload } from '../../services/chat-project-uploads.service';

export interface ConflictChoice {
  key: number;
  choice: ProjectNameConflictChoice;
}

@Component({
  selector: 'pl-project-upload-chips',
  imports: [TranslocoPipe, I18nTextPipe],
  template: `
    @if (uploads().length > 0) {
      <ul class="chips" data-testid="project-upload-chips">
        @for (u of uploads(); track u.key) {
          <li class="chip" [attr.data-phase]="u.phase" data-testid="project-upload-chip">
            <span class="chip-name" [attr.title]="u.name">{{ u.name }}</span>
            @switch (u.phase) {
              @case ('uploading') {
                <span class="chip-state" data-testid="project-upload-state">{{
                  u.percent === null
                    ? ('chat.upload.uploadingUnknown' | transloco)
                    : ('chat.upload.uploading' | transloco: { percent: u.percent })
                }}</span>
                @if (u.percent !== null) {
                  <progress class="chip-bar" max="100" [value]="u.percent" aria-hidden="true">
                    {{ u.percent }}%
                  </progress>
                }
              }
              @case ('waiting') {
                <span class="chip-state" data-testid="project-upload-state">{{
                  'chat.upload.waiting' | transloco
                }}</span>
              }
              @case ('reading') {
                <span class="chip-state" data-testid="project-upload-state">{{
                  'chat.upload.reading' | transloco
                }}</span>
              }
              @case ('indexing') {
                <span class="chip-state" data-testid="project-upload-state">{{
                  u.run
                    ? ('chat.upload.indexingFiles'
                      | transloco: { done: u.run.done, total: u.run.total })
                    : ('chat.upload.indexing' | transloco)
                }}</span>
              }
              @case ('ready') {
                <span class="chip-state chip-ready" data-testid="project-upload-state">
                  <span aria-hidden="true">&#10003;</span>
                  {{
                    (u.duplicate
                      ? chatFiles()
                        ? 'chat.upload.duplicateChat'
                        : u.inbox
                          ? 'chat.upload.duplicateInbox'
                          : 'chat.upload.duplicate'
                      : 'chat.upload.ready'
                    ) | transloco
                  }}
                </span>
                @if (u.notReplaced > 0) {
                  <span class="chip-note" role="alert" data-testid="project-upload-not-replaced">{{
                    notReplacedKey(u)
                      | transloco: { name: u.name, count: u.notReplaced, project: u.projectName }
                  }}</span>
                }
              }
              @case ('conflict') {
                <span
                  class="chip-state chip-problem"
                  role="alert"
                  data-testid="project-upload-conflict"
                  [id]="'pl-upload-conflict-' + u.key"
                  >{{
                    conflictKey(u) | transloco: { name: u.name, count: u.conflictIds.length }
                  }}</span
                >
                <span
                  class="chip-actions"
                  role="group"
                  [attr.aria-labelledby]="'pl-upload-conflict-' + u.key"
                >
                  <button
                    type="button"
                    class="pl-btn pl-btn--sm pl-btn--primary"
                    data-testid="project-upload-replace"
                    (click)="resolve.emit({ key: u.key, choice: 'replace' })"
                  >
                    {{ 'projects.detail.upload.replace' | transloco }}
                  </button>
                  <button
                    type="button"
                    class="pl-btn pl-btn--sm"
                    data-testid="project-upload-keep"
                    (click)="resolve.emit({ key: u.key, choice: 'keep' })"
                  >
                    {{
                      (u.conflictIds.length > 1
                        ? 'projects.detail.upload.keepAll'
                        : 'projects.detail.upload.keepBoth'
                      ) | transloco
                    }}
                  </button>
                </span>
              }
              @case ('failed') {
                <span
                  class="chip-state chip-problem"
                  role="alert"
                  data-testid="project-upload-failed"
                  >{{ failedText(u) | plText }}</span
                >
                @if (u.retryable) {
                  <button
                    type="button"
                    class="pl-btn pl-btn--sm"
                    data-testid="project-upload-retry"
                    [attr.aria-label]="'chat.upload.retryLabel' | transloco: { name: u.name }"
                    (click)="retry.emit(u.key)"
                  >
                    {{ 'chat.upload.retry' | transloco }}
                  </button>
                }
              }
            }
            @if (u.phase === 'waiting' || u.phase === 'reading' || u.phase === 'indexing') {
              @if (refreshFailed()) {
                <span class="chip-note" data-testid="project-upload-refresh-failed">{{
                  'projects.detail.refreshFailed' | transloco
                }}</span>
              }
            }
            <button
              type="button"
              class="chip-remove"
              data-testid="project-upload-remove"
              [attr.aria-label]="
                (u.phase === 'conflict'
                  ? 'projects.detail.upload.cancelLabel'
                  : u.phase === 'uploading'
                    ? 'chat.upload.cancelLabel'
                    : chatFiles()
                      ? 'chat.upload.deleteLabel'
                      : 'chat.upload.removeLabel'
                ) | transloco: { name: u.name }
              "
              (click)="remove.emit(u.key)"
            >
              <span aria-hidden="true">&#10005;</span>
            </button>
          </li>
        }
      </ul>
    }
  `,
  styles: [
    `
      :host {
        display: block;
      }
      .chips {
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        gap: 6px;
        margin: 0;
        padding: 0;
        list-style: none;
      }
      .chip {
        display: inline-flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 4px 8px;
        max-width: 100%;
        padding: 6px 8px 6px 12px;
        border: 1px solid var(--pl-border);
        border-radius: 16px;
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
        font-size: 0.85rem;
      }
      .chip[data-phase='failed'],
      .chip[data-phase='conflict'] {
        border-color: var(--pl-danger);
      }
      .chip-name {
        max-width: 260px;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        font-weight: 500;
      }
      .chip-state {
        color: var(--pl-fg-muted);
      }
      .chip-ready {
        color: var(--pl-success);
        font-weight: 600;
      }
      .chip-problem {
        color: var(--pl-danger);
      }
      .chip-note {
        flex-basis: 100%;
        font-size: 0.8rem;
        color: var(--pl-fg-muted);
      }
      .chip-bar {
        width: 72px;
        height: 6px;
        accent-color: var(--pl-accent);
      }
      .chip-actions {
        display: inline-flex;
        gap: 6px;
      }
      .chip-remove {
        min-width: 24px;
        min-height: 24px;
        padding: 2px 6px;
        border: none;
        border-radius: 999px;
        background: transparent;
        color: var(--pl-fg-muted);
        font-size: 0.95rem;
        line-height: 1;
        cursor: pointer;
      }
      .chip-remove:hover,
      .chip-remove:focus-visible {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      @media (pointer: coarse) {
        .chip-remove {
          min-width: 44px;
          min-height: 44px;
        }
      }
    `,
  ],
})
export class ProjectUploadChipsComponent {
  readonly uploads = input.required<readonly ChatUpload[]>();
  /** The last status refresh failed (polling goes on). */
  readonly refreshFailed = input<boolean>(false);
  /** The files of this chat (#413): texts about the chat, and removing deletes the file. */
  readonly chatFiles = input<boolean>(false);
  readonly retry = output<number>();
  readonly remove = output<number>();
  readonly resolve = output<ConflictChoice>();

  /** The replace-or-keep question for a name that is taken. */
  protected conflictKey(upload: ChatUpload): string {
    const many = upload.conflictIds.length > 1;
    if (this.chatFiles()) {
      return many ? 'chat.upload.conflictChatMany' : 'chat.upload.conflictChat';
    }
    return many ? 'projects.detail.upload.conflictMany' : 'projects.detail.upload.conflict';
  }

  /** The note when a replace could not delete the older documents. */
  protected notReplacedKey(upload: ChatUpload): string {
    const many = upload.notReplaced > 1;
    if (this.chatFiles()) {
      return many ? 'chat.upload.notReplacedChatMany' : 'chat.upload.notReplacedChat';
    }
    if (upload.inbox) {
      return many ? 'chat.upload.notReplacedInboxMany' : 'chat.upload.notReplacedInbox';
    }
    return many ? 'chat.upload.notReplacedMany' : 'chat.upload.notReplaced';
  }

  /** "Failed: <reason>". */
  protected failedText(upload: ChatUpload): I18nText {
    return i18nText('chat.upload.failed', { reason: upload.reason ?? i18nText('errors.unknown') });
  }
}
