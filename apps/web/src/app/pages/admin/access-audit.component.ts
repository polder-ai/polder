/**
 * AccessAuditPageComponent — Administration → Change log: every change to
 * roles and every import, newest first, 50 per page. "Older changes" follows
 * the API's cursor; the filter narrows the log to one role.
 *
 * A row shows when (in the browser's time zone), who, what and about which
 * role; unfolded, it shows the change per field, computed here from the
 * before/after snapshots (access-admin.util.ts), e.g. "Sources: + Files,
 * − Jira".
 *
 * The filter is a one-field Signal Form; the newest page is a resource keyed
 * on it, so picking a role reloads the log, and the older pages that were
 * added start over.
 */

import { Component, computed, inject, linkedSignal, resource, signal } from '@angular/core';
import { FormField, form } from '@angular/forms/signals';
import { TranslocoPipe } from '@jsverse/transloco';
import type {
  AccessAuditEntry,
  AccessAuditPage,
  AccessRole,
  AccessStatusResponse,
} from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { AGENT_REGISTRY } from '../../services/access.util';
import { AdminAccessService } from '../../services/admin-access.service';
import { onGatewayReconnect } from '../../services/gateway-reconnect.util';
import {
  auditActionLabel,
  auditActor,
  auditLines,
  auditTarget,
  formatAuditTime,
  roleName,
} from './access-admin.util';
import { CodeTextComponent } from './code-text.component';
import { errorDetail, injectTranslate, lastLoaded, loadFailure, reloadFailed } from './admin.util';

@Component({
  selector: 'pl-access-audit',
  imports: [FormField, TranslocoPipe, I18nTextPipe, CodeTextComponent],
  template: `
    <div class="page">
      <div class="page-head">
        <h1>{{ 'admin.audit.title' | transloco }}</h1>
        <select
          class="pl-select pl-select--inline"
          [formField]="roleFilter"
          [attr.aria-label]="'admin.audit.filterLabel' | transloco"
        >
          <option value="">{{ 'admin.audit.filterAll' | transloco }}</option>
          @for (r of roles(); track r.id) {
            <option [value]="r.id">{{ roleLabel(r) }}</option>
          }
        </select>
      </div>

      @if (accessDisabled()) {
        <div class="banner banner-warn" data-testid="access-disabled">
          <pl-code-text [text]="'admin.common.accessDisabled' | transloco" />
        </div>
      }
      @if (error(); as message) {
        <div class="banner banner-error" role="alert">{{ message | plText }}</div>
      }

      @if (loading() && entries().length === 0) {
        <p class="muted">{{ 'admin.common.loading' | transloco }}</p>
      } @else if (entries().length === 0) {
        <p class="muted">
          {{
            (roleFilter().value() ? 'admin.audit.emptyForRole' : 'admin.audit.empty') | transloco
          }}
        </p>
      } @else {
        <div class="log-head" aria-hidden="true">
          <span>{{ 'admin.audit.time' | transloco }}</span>
          <span>{{ 'admin.audit.who' | transloco }}</span>
          <span>{{ 'admin.audit.action' | transloco }}</span>
          <span>{{ 'admin.audit.target' | transloco }}</span>
          <span></span>
        </div>
        <ol class="log">
          @for (e of entries(); track e.id) {
            @let open = expanded().has(e.id);
            <li class="entry">
              <div class="entry-main">
                <time class="when" [attr.datetime]="iso(e.createdAt)">{{ when(e) }}</time>
                <span class="who">{{ actor(e) }}</span>
                <span class="what">{{ action(e) }}</span>
                <span class="target">{{ target(e) }}</span>
                <button
                  type="button"
                  class="pl-btn pl-btn--sm mini"
                  [attr.aria-expanded]="open"
                  [attr.aria-controls]="'audit-' + e.id"
                  [attr.aria-label]="
                    'admin.audit.detailsFor' | transloco: { action: action(e), target: target(e) }
                  "
                  (click)="toggle(e.id)"
                >
                  <span aria-hidden="true">{{ open ? '▾' : '▸' }}</span>
                  {{ 'admin.common.details' | transloco }}
                </button>
              </div>
              @if (open) {
                <ul class="diff" [id]="'audit-' + e.id">
                  @for (line of lines(e); track $index) {
                    <li>{{ line }}</li>
                  }
                </ul>
              }
            </li>
          }
        </ol>
        @if (moreError(); as message) {
          <div class="banner banner-error" role="alert">{{ message | plText }}</div>
        }
        @if (nextCursor()) {
          <button type="button" class="pl-btn" (click)="loadMore()" [disabled]="loadingMore()">
            {{ (loadingMore() ? 'admin.common.loading' : 'admin.audit.older') | transloco }}
          </button>
        }
      }
    </div>
  `,
  styles: [
    `
      .page {
        max-width: 1000px;
      }
      .page-head {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        margin-bottom: 14px;
      }
      h1 {
        font-size: 1.1rem;
        margin: 0;
      }
      code {
        font-family: var(--pl-font-mono);
        font-size: 0.78rem;
      }
      select {
        max-width: 60%;
      }
      .log-head,
      .entry-main {
        display: grid;
        grid-template-columns: 150px 140px 140px minmax(0, 1fr) auto;
        gap: 12px;
        align-items: center;
      }
      .log-head {
        font-size: 0.8rem;
        color: var(--pl-fg-muted);
        padding: 6px 8px;
        border-bottom: 1px solid var(--pl-border);
      }
      .log {
        list-style: none;
        margin: 0 0 12px;
        padding: 0;
      }
      .entry {
        border-bottom: 1px solid var(--pl-border);
        padding: 6px 8px;
        font-size: 0.84rem;
      }
      .when {
        color: var(--pl-fg-muted);
        font-variant-numeric: tabular-nums;
      }
      .target {
        overflow-wrap: anywhere;
      }
      .diff {
        margin: 6px 0 2px;
        padding-left: 18px;
        color: var(--pl-fg-muted);
        font-size: 0.8rem;
      }
      .diff li + li {
        margin-top: 2px;
      }
      .muted {
        color: var(--pl-fg-muted);
        font-size: 0.84rem;
      }
      .banner {
        padding: 8px 12px;
        border-radius: 6px;
        font-size: 0.82rem;
        margin: 0 0 12px;
      }
      .banner-error {
        background: color-mix(in srgb, var(--pl-danger) 10%, transparent);
        color: var(--pl-danger);
      }
      .banner-warn {
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
        border: 1px solid var(--pl-border);
      }
      /* Up to 800 px a row wraps: time and who on top, what and target
         below, the details button at the end of the first line. */
      @media (max-width: 800px) {
        .log-head {
          display: none;
        }
        .entry-main {
          grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
          gap: 2px 10px;
        }
        .when {
          grid-column: 1;
          grid-row: 1;
        }
        .who {
          grid-column: 2;
          grid-row: 1;
          overflow-wrap: anywhere;
        }
        .entry-main .mini {
          grid-column: 3;
          grid-row: 1 / span 2;
        }
        .what {
          grid-column: 1;
          grid-row: 2;
        }
        .target {
          grid-column: 2;
          grid-row: 2;
        }
        select {
          max-width: 55%;
        }
      }
    `,
  ],
})
export class AccessAuditPageComponent {
  private readonly svc = inject(AdminAccessService);
  private readonly agents = inject(AGENT_REGISTRY);
  private readonly tr = injectTranslate();

  private readonly statusRes = resource({ loader: () => this.svc.status() });
  private readonly status = lastLoaded<AccessStatusResponse | null>(this.statusRes, null);
  protected readonly accessDisabled = computed(() => this.status()?.enabled === false);

  /** For the filter; when it fails the filter only offers "All changes". */
  private readonly rolesRes = resource({ loader: () => this.svc.listRoles() });
  protected readonly roles = lastLoaded(this.rolesRes, []);

  /** The role to show; '' = everything. */
  protected readonly roleFilter = form(signal(''));

  private readonly firstPage = resource({
    params: () => ({ roleId: this.roleFilter().value() }),
    loader: ({ params }) => this.svc.audit({ roleId: params.roleId || undefined }),
  });
  /** The newest page as loaded; undefined while it loads or after it failed. */
  private readonly newest = computed(() =>
    this.firstPage.hasValue() ? this.firstPage.value() : undefined,
  );
  /** Older pages added with "Older changes"; they start over with every new first page. */
  private readonly olderPages = linkedSignal<AccessAuditPage | undefined, AccessAuditPage[]>({
    source: this.newest,
    computation: () => [],
  });
  protected readonly loading = this.firstPage.isLoading;
  protected readonly entries = computed<AccessAuditEntry[]>(() => [
    ...(this.newest()?.entries ?? []),
    ...this.olderPages().flatMap((page) => page.entries),
  ]);
  protected readonly nextCursor = computed(
    () => (this.olderPages().at(-1) ?? this.newest())?.nextCursor ?? null,
  );
  protected readonly loadingMore = signal(false);
  /** A failed "Older changes"; cleared by a new newest page. */
  protected readonly moreError = linkedSignal<AccessAuditPage | undefined, I18nText | null>({
    source: this.newest,
    computation: () => null,
  });

  protected readonly error = computed<I18nText | null>(() => {
    const failure = loadFailure(this.firstPage);
    if (failure) return i18nText('admin.audit.loadFailed', { reason: failure });
    const status = loadFailure(this.statusRes);
    return status ? i18nText('admin.common.settingsFailed', { reason: status }) : null;
  });

  /** Ids of the unfolded rows. */
  protected readonly expanded = signal<ReadonlySet<string>>(new Set());

  constructor() {
    onGatewayReconnect(() => reloadFailed(this.statusRes, this.rolesRes, this.firstPage));
  }

  protected when(e: AccessAuditEntry): string {
    return formatAuditTime(e.createdAt);
  }

  protected iso(ms: number): string {
    return new Date(ms).toISOString();
  }

  protected actor(e: AccessAuditEntry): string {
    return auditActor(e, this.tr);
  }

  protected action(e: AccessAuditEntry): string {
    return auditActionLabel(this.tr, e.action);
  }

  protected target(e: AccessAuditEntry): string {
    return auditTarget(e, this.tr);
  }

  protected lines(e: AccessAuditEntry): string[] {
    return auditLines(e, this.tr, this.agents());
  }

  /** A role in the filter: system roles by their kind, custom roles by their label. */
  protected roleLabel(role: AccessRole): string {
    return roleName(this.tr, role);
  }

  protected toggle(id: string): void {
    this.expanded.update((open) => {
      const next = new Set(open);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  }

  /** The next, older page; dropped when the filter changed meanwhile. */
  protected async loadMore(): Promise<void> {
    const cursor = this.nextCursor();
    if (!cursor || this.loadingMore()) return;
    const base = this.newest();
    const roleId = this.roleFilter().value() || undefined;
    this.loadingMore.set(true);
    this.moreError.set(null);
    try {
      const page = await this.svc.audit({ cursor, roleId });
      if (this.newest() === base) this.olderPages.update((pages) => [...pages, page]);
    } catch (err) {
      this.moreError.set(i18nText('admin.audit.moreFailed', { reason: errorDetail(err) }));
    } finally {
      this.loadingMore.set(false);
    }
  }
}
