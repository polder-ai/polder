/**
 * Auth-status — small sign-in/sign-out pill in the header.
 *
 * Renders nothing when the API has sign-in disabled (auth.enabled=false).
 * Otherwise:
 *   - "Sign in" pill when no session
 *   - "[username] · Sign out" pill when authenticated
 *
 * Up to 800 px both collapse to 40 px icon-only buttons (a person icon to log
 * in, a log-out arrow to log out). The aria-label names them and the title
 * tooltip carries the username the compact layout no longer shows.
 *
 * With roles on, the name's tooltip says what the user may do ("Access
 * via: Finance · Sources: Files · Documents: yes"); screen readers get the
 * same line as hidden text.
 */

import { Component, computed, inject } from '@angular/core';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';

import { LanguageService } from '../i18n/language.service';
import { AGENT_REGISTRY, CURRENT_ACCESS, accessSummary } from '../services/access.util';
import { AuthService } from '../services/auth.service';

@Component({
  selector: 'pl-auth-status',
  imports: [TranslocoPipe],
  template: `
    @if (auth.enabled()) {
      @if (auth.user(); as user) {
        @let name = user.username ?? user.name ?? user.sub;
        <span class="auth-status auth-status-in" data-testid="auth-status-in">
          <span class="auth-name" [attr.title]="accessSummary()">{{ name }}</span>
          @if (accessSummary(); as summary) {
            <span class="visually-hidden" data-testid="auth-access-summary">{{ summary }}</span>
          }
          <button
            type="button"
            class="auth-btn"
            data-testid="auth-logout"
            [attr.aria-label]="'auth.signOut' | transloco"
            [attr.title]="'auth.signOutAs' | transloco: { name: name }"
            (click)="onLogout()"
          >
            <svg
              class="auth-icon"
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
              <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
              <polyline points="16 17 21 12 16 7" />
              <line x1="21" y1="12" x2="9" y2="12" />
            </svg>
            <span class="auth-label">{{ 'auth.signOut' | transloco }}</span>
          </button>
        </span>
      } @else if (!auth.loading()) {
        <button
          type="button"
          class="auth-btn auth-btn-primary"
          data-testid="auth-login"
          [attr.aria-label]="'auth.signIn' | transloco"
          [attr.title]="'auth.signIn' | transloco"
          (click)="auth.login()"
        >
          <svg
            class="auth-icon"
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
            <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" />
            <circle cx="12" cy="7" r="4" />
          </svg>
          <span class="auth-label">{{ 'auth.signIn' | transloco }}</span>
        </button>
      }
    }
  `,
  styles: [
    `
      :host {
        display: inline-flex;
        align-items: center;
      }
      .auth-status {
        display: inline-flex;
        align-items: center;
        gap: 8px;
        font-size: 0.82rem;
        color: var(--pl-fg-muted);
      }
      .auth-name {
        max-width: 160px;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }
      .auth-btn {
        background: transparent;
        border: 1px solid var(--pl-border);
        color: var(--pl-fg);
        padding: 4px 10px;
        border-radius: 6px;
        cursor: pointer;
        font-size: 0.78rem;
      }
      .auth-btn:hover {
        background: var(--pl-hover);
      }
      .auth-btn-primary {
        background: var(--pl-bg-muted);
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
      /* The icons only belong to the compact header below. */
      .auth-icon {
        display: none;
      }
      /* Compact header: icon-only buttons with a 40 px touch target. Log in
         keeps its bordered fill so it still reads as the thing to do. */
      @media (max-width: 800px) {
        .auth-name,
        .auth-label {
          display: none;
        }
        .auth-icon {
          display: block;
        }
        .auth-btn {
          display: inline-flex;
          align-items: center;
          justify-content: center;
          width: 40px;
          height: 40px;
          padding: 0;
        }
        .auth-btn:not(.auth-btn-primary) {
          border-color: transparent;
          color: var(--pl-fg-muted);
        }
        .auth-btn:not(.auth-btn-primary):hover {
          color: var(--pl-fg);
        }
      }
    `,
  ],
})
export class AuthStatusComponent {
  protected readonly auth = inject(AuthService);
  private readonly access = inject(CURRENT_ACCESS);
  private readonly agents = inject(AGENT_REGISTRY);
  private readonly transloco = inject(TranslocoService);
  private readonly language = inject(LanguageService);

  /** "My access" in one line, in the active language; null without roles. */
  protected readonly accessSummary = computed(() => {
    this.language.lang();
    return accessSummary(
      this.access(),
      (key, params) => this.transloco.translate(key, params),
      this.agents(),
    );
  });

  protected onLogout(): void {
    void this.auth.logout();
  }
}
