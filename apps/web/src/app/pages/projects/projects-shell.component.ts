/**
 * ProjectsShellComponent — layout for the /projects section: a top bar (back
 * to chat, title, language switch, theme toggle, sign-in status) above the
 * page in a router-outlet. Gated on `capabilities.projects.available` at the
 * route level (projectsGuard).
 *
 * Like the chat page and the admin shell, it runs the connectivity poll and
 * shows the offline banner above its top bar: a projects page can be the
 * first page opened, with no chat page to start the poll. The login overlay
 * is mounted here as well, so a session that ends while a user works here
 * asks for a manual login the same way.
 */

import { Component, inject } from '@angular/core';
import { RouterLink, RouterOutlet } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';

import { AuthStatusComponent } from '../../components/auth-status.component';
import { ErrorBannerComponent } from '../../components/error-banner.component';
import { LanguageSwitchComponent } from '../../components/language-switch.component';
import { LoginRequiredOverlayComponent } from '../../components/login-required-overlay.component';
import { ThemeToggleComponent } from '../../components/theme-toggle.component';
import { ConnectivityService } from '../../services/connectivity.service';

@Component({
  selector: 'pl-projects-shell',
  imports: [
    RouterOutlet,
    RouterLink,
    ErrorBannerComponent,
    LanguageSwitchComponent,
    ThemeToggleComponent,
    AuthStatusComponent,
    LoginRequiredOverlayComponent,
    TranslocoPipe,
  ],
  template: `
    <pl-login-required-overlay />
    <div class="shell">
      <pl-error-banner />
      <header class="shell-header">
        <a
          routerLink="/"
          class="back"
          data-testid="projects-back"
          [attr.aria-label]="'projects.back' | transloco"
          [attr.title]="'projects.back' | transloco"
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
          <span class="back-text">&larr; {{ 'projects.back' | transloco }}</span>
        </a>
        <span class="shell-title">{{ 'projects.title' | transloco }}</span>
        <div class="shell-actions">
          <pl-language-switch />
          <pl-theme-toggle />
          <pl-auth-status />
        </div>
      </header>
      <main class="shell-content"><router-outlet /></main>
    </div>
  `,
  styles: [
    `
      /* The offline banner and the section share exactly one viewport
         height, as on the chat page: the pages scroll inside the content. */
      .shell {
        display: flex;
        flex-direction: column;
        height: 100dvh;
        background: var(--pl-bg);
        color: var(--pl-fg);
      }
      .shell-header {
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
      .shell-title {
        font-weight: 600;
        font-size: 0.95rem;
      }
      .shell-actions {
        margin-left: auto;
        display: inline-flex;
        align-items: center;
        gap: 10px;
      }
      .shell-content {
        flex: 1;
        min-height: 0;
        min-width: 0;
        overflow: auto;
        padding: 20px 24px;
      }
      /* Compact top bar: back arrow + title on the left, 40 px icon buttons
         on the right, all on one row. */
      @media (max-width: 800px) {
        .shell-header {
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
        .shell-title {
          min-width: 0;
          overflow: hidden;
          text-overflow: ellipsis;
          white-space: nowrap;
        }
        .shell-actions {
          gap: 0;
        }
        .shell-content {
          padding: 16px 12px;
        }
      }
    `,
  ],
})
export class ProjectsShellComponent {
  // Instantiating ConnectivityService starts the healthz poll, also when a
  // projects page is the first page opened.
  private readonly _connectivity = inject(ConnectivityService);
}
