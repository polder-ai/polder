/**
 * Projects entry button — a folder icon in the chat header that opens the
 * projects page (/projects). Rendered only while the capabilities say
 * projects are available for this user (`projects.available`); a UX gate, the
 * gateway's guards are authoritative. Styled like the other ghost buttons of
 * the header (admin entry, theme toggle), including their 40 px compact size
 * up to 800 px.
 */

import { Component, computed, inject } from '@angular/core';
import { RouterLink } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';

import { CapabilitiesService } from '../services/capabilities.service';

@Component({
  selector: 'pl-projects-entry-button',
  imports: [RouterLink, TranslocoPipe],
  template: `
    @if (available()) {
      <a
        routerLink="/projects"
        class="projects-btn"
        [attr.aria-label]="'shell.header.projects' | transloco"
        [attr.title]="'shell.header.projects' | transloco"
        data-testid="projects-entry"
      >
        <svg
          width="16"
          height="16"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
        >
          <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
        </svg>
      </a>
    }
  `,
  styles: [
    `
      :host {
        display: inline-flex;
        align-items: center;
      }
      .projects-btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        width: 32px;
        height: 32px;
        background: transparent;
        border: 1px solid var(--pl-border);
        border-radius: 6px;
        color: var(--pl-fg);
        cursor: pointer;
        text-decoration: none;
      }
      .projects-btn:hover {
        background: var(--pl-hover);
      }
      /* Compact header: a 40 px ghost button like its icon neighbours. */
      @media (max-width: 800px) {
        .projects-btn {
          width: 40px;
          height: 40px;
          border-color: transparent;
          color: var(--pl-fg-muted);
        }
        .projects-btn:hover {
          color: var(--pl-fg);
        }
        .projects-btn svg {
          width: 18px;
          height: 18px;
        }
      }
    `,
  ],
})
export class ProjectsEntryButtonComponent {
  private readonly capabilities = inject(CapabilitiesService);

  protected readonly available = computed<boolean>(
    () => this.capabilities.capabilities().projects?.available === true,
  );
}
