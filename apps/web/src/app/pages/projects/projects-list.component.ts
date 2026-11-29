/**
 * ProjectsListPageComponent — /projects: the user's projects, newest change
 * first. A form creates a project; every row opens the project, renames it
 * inline (Enter saves, Escape cancels) and deletes it after a confirmation
 * that says what goes with it.
 *
 * Focus follows the inline edit (into the field, back to the row's Rename
 * button when it ends), and after a delete moves to the page heading, as the
 * row it belonged to is gone. Every failure shows the text for the gateway's
 * error code (`errors.api.project_*`) in an alert above the list.
 */

import {
  Component,
  ElementRef,
  Injector,
  afterNextRender,
  computed,
  inject,
  signal,
  viewChild,
} from '@angular/core';
import { RouterLink } from '@angular/router';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import { PROJECT_NAME_MAX_LENGTH, type Project } from '@polder-ai/shared-types';
import { firstValueFrom } from 'rxjs';

import { ConfirmDialogComponent } from '../../components/confirm-dialog.component';
import { type I18nText } from '../../i18n/i18n-text';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { LanguageService } from '../../i18n/language.service';
import { ProjectsService } from '../../services/projects.service';
import { formatBytes, projectErrorText } from '../../services/projects.util';

@Component({
  selector: 'pl-projects-list',
  imports: [RouterLink, TranslocoPipe, I18nTextPipe, ConfirmDialogComponent],
  template: `
    <div class="page">
      <h1 #heading tabindex="-1">{{ 'projects.list.heading' | transloco }}</h1>
      <p class="intro">{{ 'projects.list.intro' | transloco }}</p>

      <form class="create" data-testid="project-create-form" (submit)="onCreate($event)">
        <label class="visually-hidden" for="pl-project-create-name">
          {{ 'projects.list.create.label' | transloco }}
        </label>
        <input
          #createInput
          id="pl-project-create-name"
          class="field"
          type="text"
          autocomplete="off"
          data-testid="project-create-name"
          [attr.maxlength]="nameMax"
          [attr.placeholder]="'projects.list.create.placeholder' | transloco"
          [value]="newName()"
          [disabled]="creating()"
          (input)="newName.set(createInput.value)"
        />
        <button
          type="submit"
          class="btn btn-primary"
          data-testid="project-create-submit"
          [disabled]="creating() || newName().trim() === ''"
        >
          {{
            (creating() ? 'projects.list.create.busy' : 'projects.list.create.submit') | transloco
          }}
        </button>
      </form>

      @if (error(); as message) {
        <div class="banner banner-error" role="alert" data-testid="projects-error">
          {{ message | plText }}
          @if (loadFailed()) {
            <button type="button" class="btn" data-testid="projects-retry" (click)="load()">
              {{ 'projects.list.retry' | transloco }}
            </button>
          }
        </div>
      }

      @if (loading() && !projects.loaded()) {
        <p class="muted" data-testid="projects-loading">
          {{ 'projects.list.loading' | transloco }}
        </p>
      } @else if (projects.projects().length === 0) {
        @if (!loadFailed()) {
          <p class="muted" data-testid="projects-empty">{{ 'projects.list.empty' | transloco }}</p>
        }
      } @else {
        <ul class="rows" [attr.aria-label]="'projects.list.listLabel' | transloco">
          @for (p of projects.projects(); track p.id) {
            <li class="row" [attr.data-testid]="'project-row-' + p.id">
              @if (renaming()?.id === p.id) {
                <form class="rename" (submit)="onRenameSubmit($event, p)">
                  <label class="visually-hidden" [for]="'pl-project-rename-' + p.id">
                    {{ 'projects.list.renameField' | transloco: { name: p.name } }}
                  </label>
                  <input
                    #renameInput
                    [id]="'pl-project-rename-' + p.id"
                    class="field"
                    type="text"
                    autocomplete="off"
                    data-testid="project-rename-input"
                    [attr.maxlength]="nameMax"
                    [value]="renaming()?.value ?? ''"
                    (input)="onRenameInput(renameInput.value)"
                    (keydown.escape)="cancelRename(p.id)"
                  />
                  <button
                    type="submit"
                    class="btn btn-primary"
                    data-testid="project-rename-save"
                    [attr.aria-label]="'projects.list.saveLabel' | transloco: { name: p.name }"
                    [disabled]="busyId() === p.id || (renaming()?.value ?? '').trim() === ''"
                  >
                    {{ 'projects.list.save' | transloco }}
                  </button>
                  <button
                    type="button"
                    class="btn"
                    data-testid="project-rename-cancel"
                    (click)="cancelRename(p.id)"
                  >
                    {{ 'common.actions.cancel' | transloco }}
                  </button>
                </form>
              } @else {
                <div class="row-main">
                  <a
                    class="row-name"
                    [routerLink]="['/projects', p.id]"
                    [attr.aria-label]="'projects.list.openLabel' | transloco: { name: p.name }"
                    data-testid="project-open"
                    >{{ p.name }}</a
                  >
                  <span class="row-meta">
                    {{
                      'projects.list.summary'
                        | transloco: { count: p.documentCount, size: size(p.totalBytes) }
                    }}
                    ·
                    {{ 'projects.list.updated' | transloco: { date: date(p.updatedAt) } }}
                  </span>
                </div>
                <div class="row-actions">
                  <button
                    type="button"
                    class="btn"
                    data-testid="project-rename"
                    [attr.data-rename-for]="p.id"
                    [attr.aria-label]="'projects.list.renameLabel' | transloco: { name: p.name }"
                    [disabled]="busyId() === p.id"
                    (click)="startRename(p)"
                  >
                    {{ 'projects.list.rename' | transloco }}
                  </button>
                  <button
                    type="button"
                    class="btn btn-danger"
                    data-testid="project-delete"
                    [attr.aria-label]="'projects.list.deleteLabel' | transloco: { name: p.name }"
                    [disabled]="busyId() === p.id"
                    (click)="askDelete(p)"
                  >
                    {{ 'projects.list.delete' | transloco }}
                  </button>
                </div>
              }
            </li>
          }
        </ul>
      }

      <pl-confirm-dialog
        [open]="deleteTarget() !== null"
        [title]="'projects.list.deleteTitle' | transloco"
        [message]="deleteMessage()"
        [confirmLabel]="'projects.list.deleteConfirm' | transloco"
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
      h1 {
        font-size: 1.2rem;
        margin: 0 0 6px;
      }
      h1:focus {
        outline: none;
      }
      .intro {
        margin: 0 0 16px;
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
        line-height: 1.45;
      }
      .create,
      .rename {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        align-items: center;
      }
      .create {
        margin-bottom: 16px;
      }
      .field {
        flex: 1 1 220px;
        min-width: 0;
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        border-radius: 6px;
        padding: 7px 10px;
        font: inherit;
        font-size: 0.9rem;
      }
      .btn {
        background: transparent;
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 6px 14px;
        border-radius: 6px;
        cursor: pointer;
        font: inherit;
        font-size: 0.84rem;
      }
      .btn:hover:not(:disabled) {
        background: var(--pl-hover);
      }
      .btn:disabled {
        opacity: 0.5;
        cursor: default;
      }
      .btn-primary {
        background: var(--pl-accent);
        border-color: var(--pl-accent);
        color: var(--pl-on-accent);
      }
      .btn-primary:hover:not(:disabled) {
        background: var(--pl-accent);
        filter: brightness(1.08);
      }
      .btn-danger {
        color: var(--pl-danger);
      }
      .muted {
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
      }
      .banner {
        padding: 8px 12px;
        border-radius: 6px;
        font-size: 0.84rem;
        margin: 0 0 14px;
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        align-items: center;
      }
      .banner-error {
        background: color-mix(in srgb, var(--pl-danger) 10%, transparent);
        color: var(--pl-danger);
      }
      .rows {
        list-style: none;
        margin: 0;
        padding: 0;
        display: flex;
        flex-direction: column;
        gap: 8px;
      }
      .row {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: space-between;
        gap: 8px 16px;
        padding: 10px 12px;
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        background: var(--pl-bg-muted);
      }
      .row-main {
        display: flex;
        flex-direction: column;
        gap: 2px;
        min-width: 0;
        flex: 1 1 260px;
      }
      .row-name {
        font-weight: 600;
        overflow-wrap: anywhere;
      }
      .row-meta {
        font-size: 0.8rem;
        color: var(--pl-fg-muted);
      }
      .row-actions {
        display: flex;
        gap: 8px;
      }
      .rename {
        flex: 1 1 100%;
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
export class ProjectsListPageComponent {
  protected readonly projects = inject(ProjectsService);
  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);
  private readonly host: ElementRef<HTMLElement> = inject(ElementRef);
  private readonly injector = inject(Injector);
  private readonly heading = viewChild<ElementRef<HTMLElement>>('heading');

  protected readonly nameMax = PROJECT_NAME_MAX_LENGTH;
  protected readonly newName = signal<string>('');
  protected readonly creating = signal<boolean>(false);
  protected readonly loading = signal<boolean>(false);
  protected readonly loadFailed = signal<boolean>(false);
  /** The project whose rename or delete call is running. */
  protected readonly busyId = signal<string | null>(null);
  protected readonly error = signal<I18nText | null>(null);
  /** The row being renamed, with the text in its field. */
  protected readonly renaming = signal<{ id: string; value: string } | null>(null);
  /** The project the delete confirmation is about. */
  protected readonly deleteTarget = signal<Project | null>(null);

  protected readonly deleteMessage = computed<string>(() => {
    const target = this.deleteTarget();
    this.language.lang();
    return target
      ? this.i18n.translate('projects.list.deleteMessage', {
          name: target.name,
          count: target.documentCount,
        })
      : '';
  });

  constructor() {
    this.load();
  }

  load(): void {
    this.loading.set(true);
    this.loadFailed.set(false);
    this.error.set(null);
    this.projects.list().subscribe({
      next: () => this.loading.set(false),
      error: (err: unknown) => {
        this.loading.set(false);
        this.loadFailed.set(true);
        this.error.set(projectErrorText(err));
      },
    });
  }

  protected size(bytes: number): string {
    return formatBytes(bytes);
  }

  /** Medium date and short time in the active language. */
  protected date(ms: number): string {
    return new Intl.DateTimeFormat(this.language.lang(), {
      dateStyle: 'medium',
      timeStyle: 'short',
    }).format(ms);
  }

  protected async onCreate(event: Event): Promise<void> {
    event.preventDefault();
    const name = this.newName().trim();
    if (!name || this.creating()) {
      return;
    }
    this.creating.set(true);
    this.error.set(null);
    this.loadFailed.set(false);
    try {
      await firstValueFrom(this.projects.create(name));
      this.newName.set('');
    } catch (err) {
      this.error.set(projectErrorText(err));
    } finally {
      this.creating.set(false);
    }
  }

  protected startRename(project: Project): void {
    this.renaming.set({ id: project.id, value: project.name });
    afterNextRender(
      () => {
        const field = this.host.nativeElement.querySelector<HTMLInputElement>(
          '[data-testid="project-rename-input"]',
        );
        field?.focus();
        field?.select();
      },
      { injector: this.injector },
    );
  }

  protected onRenameInput(value: string): void {
    this.renaming.update((r) => (r ? { ...r, value } : r));
  }

  protected cancelRename(id: string): void {
    this.renaming.set(null);
    this.focusRenameButton(id);
  }

  protected async onRenameSubmit(event: Event, project: Project): Promise<void> {
    event.preventDefault();
    const edit = this.renaming();
    if (!edit || edit.id !== project.id || this.busyId()) {
      return;
    }
    const name = edit.value.trim();
    if (!name) {
      return;
    }
    if (name === project.name) {
      this.cancelRename(project.id);
      return;
    }
    this.busyId.set(project.id);
    this.error.set(null);
    try {
      await firstValueFrom(this.projects.rename(project.id, name));
      this.renaming.set(null);
      this.focusRenameButton(project.id);
    } catch (err) {
      // The field stays, with what the user typed, next to the reason.
      this.error.set(projectErrorText(err));
    } finally {
      this.busyId.set(null);
    }
  }

  protected askDelete(project: Project): void {
    this.deleteTarget.set(project);
  }

  protected async confirmDelete(): Promise<void> {
    const target = this.deleteTarget();
    this.deleteTarget.set(null);
    if (!target) {
      return;
    }
    this.busyId.set(target.id);
    this.error.set(null);
    try {
      await firstValueFrom(this.projects.remove(target.id));
      // The row is gone, and so is the control that had focus.
      afterNextRender(() => this.heading()?.nativeElement.focus(), { injector: this.injector });
    } catch (err) {
      this.error.set(projectErrorText(err));
    } finally {
      this.busyId.set(null);
    }
  }

  /** Puts focus back on a row's Rename button once its edit has ended. */
  private focusRenameButton(id: string): void {
    afterNextRender(
      () =>
        this.host.nativeElement
          .querySelector<HTMLElement>(`button[data-rename-for="${id}"]`)
          ?.focus(),
      { injector: this.injector },
    );
  }
}
