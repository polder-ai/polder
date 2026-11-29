/**
 * pl-project-picker — the composer's choice of where answers come from: all
 * sources (the default) or one of the user's projects.
 *
 * Choosing a project makes ChatService send `projectId` (and never `sources`)
 * with the next questions; "All sources" goes back to the normal fan-out.
 * Hidden unless the capabilities say projects are available, and then the
 * list loads once (ProjectsService, shared with the projects page). A chosen
 * project that is not on the loaded list any more (deleted on the projects
 * page or elsewhere) is dropped, so the composer never sends an id the gateway
 * would refuse.
 *
 * A native <select>, so keyboard and screen readers work as they do
 * everywhere; the "Manage projects" link leads to the projects page.
 */

import { Component, computed, effect, inject, signal, untracked } from '@angular/core';
import { RouterLink } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';

import { CapabilitiesService } from '../../services/capabilities.service';
import { ChatService } from '../../services/chat.service';
import { ProjectsService } from '../../services/projects.service';

@Component({
  selector: 'pl-project-picker',
  imports: [RouterLink, TranslocoPipe],
  template: `
    @if (visible()) {
      <div class="picker" data-testid="project-picker">
        <label class="picker-label" for="pl-project-picker-select">
          {{ 'chat.project.label' | transloco }}
        </label>
        <select
          id="pl-project-picker-select"
          class="picker-select"
          data-testid="project-select"
          [attr.aria-describedby]="selected() ? 'pl-project-picker-hint' : null"
          (change)="onChange($event)"
        >
          <option value="" [selected]="!selected()">{{ 'chat.project.none' | transloco }}</option>
          @for (p of projects.projects(); track p.id) {
            <option [value]="p.id" [selected]="p.id === selected()">{{ p.name }}</option>
          }
        </select>
        <a class="picker-manage" routerLink="/projects" data-testid="project-manage">
          {{ 'chat.project.manage' | transloco }}
        </a>
        @if (loadFailed()) {
          <p class="picker-note picker-error" role="alert" data-testid="project-load-failed">
            {{ 'chat.project.loadFailed' | transloco }}
            <button type="button" class="picker-retry" (click)="load()">
              {{ 'chat.project.retry' | transloco }}
            </button>
          </p>
        }
        @if (selected()) {
          <p class="picker-note" id="pl-project-picker-hint" data-testid="project-hint">
            {{ 'chat.project.hint' | transloco }}
          </p>
        }
      </div>
    }
  `,
  styles: [
    `
      /* Spans the composer's column; takes no room (and no gap) while hidden. */
      :host {
        display: block;
        align-self: stretch;
      }
      :host(:empty) {
        display: none;
      }
      .picker {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 6px 10px;
        font-size: 0.85rem;
      }
      .picker-label {
        color: var(--pl-fg-muted);
      }
      .picker-select {
        min-width: 0;
        max-width: 100%;
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        border-radius: 6px;
        padding: 5px 8px;
        font: inherit;
      }
      .picker-manage {
        margin-left: auto;
        font-size: 0.82rem;
      }
      .picker-note {
        flex-basis: 100%;
        margin: 0;
        font-size: 0.8rem;
        line-height: 1.4;
        color: var(--pl-fg-muted);
      }
      .picker-error {
        color: var(--pl-danger);
      }
      .picker-retry {
        margin-left: 6px;
        background: transparent;
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        border-radius: 6px;
        padding: 2px 8px;
        cursor: pointer;
        font: inherit;
      }
      .picker-retry:hover {
        background: var(--pl-hover);
      }
    `,
  ],
})
export class ProjectPickerComponent {
  private readonly chat = inject(ChatService);
  private readonly capabilities = inject(CapabilitiesService);
  protected readonly projects = inject(ProjectsService);

  protected readonly loadFailed = signal<boolean>(false);
  private requested = false;

  /** Projects are usable for this user: the picker shows. */
  readonly visible = computed<boolean>(
    () => this.capabilities.capabilities().projects?.available === true,
  );

  protected readonly selected = this.chat.projectId;

  constructor() {
    // The list loads once, when the picker first shows.
    effect(() => {
      if (this.visible() && !this.requested) {
        this.requested = true;
        untracked(() => this.load());
      }
    });
    // A chosen project that is not on the loaded list any more is dropped.
    effect(() => {
      const id = this.selected();
      if (id && this.projects.loaded() && !this.projects.projects().some((p) => p.id === id)) {
        untracked(() => this.chat.selectProject(null));
      }
    });
  }

  load(): void {
    this.loadFailed.set(false);
    this.projects.list().subscribe({ error: () => this.loadFailed.set(true) });
  }

  protected onChange(event: Event): void {
    const value = (event.target as HTMLSelectElement).value;
    this.chat.selectProject(value === '' ? null : value);
  }
}
