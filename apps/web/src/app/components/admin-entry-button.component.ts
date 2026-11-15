/**
 * Admin entry button — a gear icon in the chat header that opens the
 * administration (/admin). Rendered ONLY for members of the configured admin
 * group, or, with sign-in off, for the browser that claimed the single-user
 * admin (`admin` in the capabilities); a UX gate, the API's RoleGuard is
 * authoritative. Ghost-button
 * styling mirrors
 * pl-theme-toggle / pl-auth-status, including their 40 px compact size up to
 * 800 px.
 */

import { Component, inject } from '@angular/core';
import { RouterLink } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';

import { AuthService } from '../services/auth.service';
import { CapabilitiesService } from '../services/capabilities.service';

@Component({
  selector: 'pl-admin-entry-button',
  imports: [RouterLink, TranslocoPipe],
  template: `
    @if (auth.user()?.admin || capabilities.capabilities().admin) {
      <a
        routerLink="/admin"
        class="admin-btn"
        [attr.aria-label]="'shell.admin.open' | transloco"
        [attr.title]="'shell.admin.title' | transloco"
        data-testid="admin-entry"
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
          <circle cx="12" cy="12" r="3" />
          <path
            d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"
          />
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
      .admin-btn {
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
      .admin-btn:hover {
        background: var(--pl-hover);
      }
      /* Compact header: a 40 px ghost button like its icon neighbours. */
      @media (max-width: 800px) {
        .admin-btn {
          width: 40px;
          height: 40px;
          border-color: transparent;
          color: var(--pl-fg-muted);
        }
        .admin-btn:hover {
          color: var(--pl-fg);
        }
        .admin-btn svg {
          width: 18px;
          height: 18px;
        }
      }
    `,
  ],
})
export class AdminEntryButtonComponent {
  protected readonly auth = inject(AuthService);
  protected readonly capabilities = inject(CapabilitiesService);
}
