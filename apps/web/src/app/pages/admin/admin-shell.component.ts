/**
 * AdminShellComponent — layout for the /admin section: a top bar (back to
 * chat, language switch, theme toggle, sign-in status) and a left
 * sub-sidebar hosting a router-outlet, with the access pages (Roles, Change
 * log) and the platform pages (Settings, Indexing, Answer feedback; in single-user mode
 * also the documents folder, which the setup wizard at /setup changes). Gated on the
 * configured admin group, or the single-user admin, at the route level
 * (adminGuard).
 *
 * Like the chat page, the shell runs the connectivity poll and shows the
 * offline banner above its top bar. An admin page can be the first page
 * opened (a bookmark, a reload), with no chat page to start the poll; without
 * it a gateway outage would go unnoticed, and the pages would never load
 * again what failed meanwhile (onGatewayReconnect).
 *
 * Up to 800 px the top bar is compact like the chat header (an icon-only back
 * link and 40 px icon buttons) and the sub-sidebar becomes tabs above the
 * content, so the pages keep the full screen width; the group's heading then
 * leads its tabs. The tabs wrap instead of scrolling: every page is in view,
 * the open one too, on a phone of 360 px.
 *
 * The login overlay is mounted here as on the chat page, so a session that
 * ends while an admin works here asks for a manual login the same way.
 */

import { Component, inject } from '@angular/core';
import { RouterLink, RouterLinkActive, RouterOutlet } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';

import { AuthStatusComponent } from '../../components/auth-status.component';
import { ErrorBannerComponent } from '../../components/error-banner.component';
import { LanguageSwitchComponent } from '../../components/language-switch.component';
import { LoginRequiredOverlayComponent } from '../../components/login-required-overlay.component';
import { ThemeToggleComponent } from '../../components/theme-toggle.component';
import { AuthService } from '../../services/auth.service';
import { ConnectivityService } from '../../services/connectivity.service';

@Component({
  selector: 'pl-admin-shell',
  imports: [
    RouterOutlet,
    RouterLink,
    RouterLinkActive,
    ErrorBannerComponent,
    LanguageSwitchComponent,
    ThemeToggleComponent,
    AuthStatusComponent,
    LoginRequiredOverlayComponent,
    TranslocoPipe,
  ],
  template: `
    <pl-login-required-overlay />
    <div class="admin">
      <pl-error-banner />
      <header class="admin-header">
        <a
          routerLink="/"
          class="back"
          data-testid="admin-back"
          [attr.aria-label]="'shell.admin.back' | transloco"
          [attr.title]="'shell.admin.back' | transloco"
        >
          <svg
            class="back-icon"
            aria-hidden="true"
            viewBox="0 0 24 24"
            width="18"
            height="18"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <line x1="19" y1="12" x2="5" y2="12" />
            <polyline points="12 19 5 12 12 5" />
          </svg>
          <span class="back-text">&larr; {{ 'shell.admin.back' | transloco }}</span>
        </a>
        <span class="admin-title">{{ 'shell.admin.title' | transloco }}</span>
        <div class="admin-actions">
          <pl-language-switch />
          <pl-theme-toggle />
          <pl-auth-status />
        </div>
      </header>
      <div class="admin-body">
        <nav class="admin-nav" [attr.aria-label]="'shell.admin.nav' | transloco">
          <div class="nav-group" role="group" aria-labelledby="admin-nav-access">
            <span class="nav-heading" id="admin-nav-access">{{
              'shell.admin.access' | transloco
            }}</span>
            <a
              routerLink="roles"
              routerLinkActive="active"
              ariaCurrentWhenActive="page"
              class="nav-item"
            >
              {{ 'shell.admin.roles' | transloco }}
            </a>
            <a
              routerLink="audit"
              routerLinkActive="active"
              ariaCurrentWhenActive="page"
              class="nav-item"
            >
              {{ 'shell.admin.audit' | transloco }}
            </a>
          </div>
          <div class="nav-group" role="group" aria-labelledby="admin-nav-platform">
            <span class="nav-heading" id="admin-nav-platform">{{
              'shell.admin.platform' | transloco
            }}</span>
            <a
              routerLink="settings"
              routerLinkActive="active"
              ariaCurrentWhenActive="page"
              class="nav-item"
            >
              {{ 'shell.admin.settings' | transloco }}
            </a>
            <a
              routerLink="indexing"
              routerLinkActive="active"
              ariaCurrentWhenActive="page"
              class="nav-item"
            >
              {{ 'shell.admin.indexing' | transloco }}
            </a>
            <a
              routerLink="feedback"
              routerLinkActive="active"
              ariaCurrentWhenActive="page"
              class="nav-item"
            >
              {{ 'shell.admin.feedback' | transloco }}
            </a>
            @if (!auth.enabled()) {
              <a routerLink="/setup" class="nav-item" data-testid="admin-folder">
                {{ 'shell.admin.folder' | transloco }}
              </a>
            }
          </div>
        </nav>
        <main class="admin-content"><router-outlet /></main>
      </div>
    </div>
  `,
  styles: [
    `
      /* The offline banner and the section share exactly one viewport
         height, as on the chat page: the banner never pushes the page below
         the fold, and the pages scroll inside .admin-content. */
      .admin {
        display: flex;
        flex-direction: column;
        height: 100dvh;
        background: var(--pl-bg);
        color: var(--pl-fg);
      }
      .admin-header {
        display: flex;
        align-items: center;
        gap: 16px;
        padding: 12px 20px;
        border-bottom: 1px solid var(--pl-border);
      }
      .back {
        color: var(--pl-fg-muted);
        text-decoration: none;
        font-size: 0.82rem;
      }
      .back:hover {
        color: var(--pl-fg);
      }
      /* The arrow icon only belongs to the compact top bar below. */
      .back-icon {
        display: none;
      }
      .admin-title {
        font-weight: 600;
        font-size: 0.95rem;
      }
      .admin-actions {
        margin-left: auto;
        display: inline-flex;
        align-items: center;
        gap: 10px;
      }
      .admin-body {
        display: flex;
        flex: 1;
        min-height: 0;
      }
      .admin-nav {
        width: 240px;
        flex-shrink: 0;
        border-right: 1px solid var(--pl-border);
        padding: 12px 8px;
        display: flex;
        flex-direction: column;
        gap: 14px;
      }
      .nav-group {
        display: flex;
        flex-direction: column;
        gap: 2px;
      }
      .nav-heading {
        padding: 0 12px 4px;
        font-size: 0.72rem;
        font-weight: 600;
        letter-spacing: 0.04em;
        text-transform: uppercase;
        color: var(--pl-fg-muted);
      }
      .nav-item {
        display: block;
        padding: 8px 12px;
        border-radius: 6px;
        color: var(--pl-fg-muted);
        text-decoration: none;
        font-size: 0.86rem;
      }
      .nav-item:hover {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      .nav-item.active {
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
      }
      /* Only 2px apart, and the next item's fill would paint over a ring
         outside this one: the shared focus ring goes inside. */
      .nav-item:focus-visible {
        outline-offset: -2px;
      }
      .admin-content {
        flex: 1;
        min-width: 0;
        overflow: auto;
        padding: 20px 24px;
      }
      /* Compact top bar: back arrow + title on the left, 40 px icon buttons
         on the right, all on one row. */
      @media (max-width: 800px) {
        .admin-header {
          gap: 8px;
          padding: 8px;
        }
        .back {
          display: inline-flex;
          align-items: center;
          justify-content: center;
          flex-shrink: 0;
          width: 40px;
          height: 40px;
          border-radius: 6px;
        }
        .back:hover {
          background: var(--pl-hover);
        }
        .back-icon {
          display: block;
        }
        .back-text {
          display: none;
        }
        .admin-title {
          min-width: 0;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .admin-actions {
          gap: 0;
        }
        /* The section nav becomes tabs above the page, which keeps the full
           width. They wrap: in a scrolling row the open page's tab could be
           out of view, with nothing to say that there are more. */
        .admin-body {
          flex-direction: column;
        }
        .admin-nav {
          width: auto;
          flex-direction: row;
          flex-wrap: wrap;
          gap: 4px 16px;
          padding: 8px;
          border-right: 0;
          border-bottom: 1px solid var(--pl-border);
        }
        .nav-group {
          flex-direction: row;
          flex-wrap: wrap;
          align-items: center;
          gap: 4px;
        }
        .nav-heading {
          padding: 0 4px;
        }
        .nav-item {
          display: inline-flex;
          align-items: center;
          min-height: 40px;
          box-sizing: border-box;
        }
        .admin-content {
          flex: 1 1 auto;
          min-height: 0;
          padding: 16px 12px;
        }
      }
    `,
  ],
})
export class AdminShellComponent {
  // Instantiating ConnectivityService starts the healthz poll, also when an
  // admin page is the first page opened.
  private readonly _connectivity = inject(ConnectivityService);
  /** Single-user mode (no sign-in) has the setup wizard, where the documents folder is set. */
  protected readonly auth = inject(AuthService);
}
