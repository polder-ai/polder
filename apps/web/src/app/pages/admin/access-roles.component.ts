/**
 * AccessRolesPageComponent — Administration → Roles: master-detail management
 * of access roles.
 *
 * Left: the system roles Administrator (locked) and Standard on top, then the
 * custom roles by label, each with its group in mono and badges; the list
 * head exports the whole policy as JSON and imports one (dry run first, then
 * apply). Right: the role form — Binding, Sources and Features. The
 * preview panel ("View effect") shows what the resolver grants for chosen
 * roles or groups.
 *
 * System roles are locked as the API locks them: the Administrator cannot be
 * edited at all (its rights come from adminGroup in the configuration, so
 * the admin cannot lock themself out); Standard can change everything but
 * its binding, stays active and cannot be deleted.
 *
 * The form is a Signal Form over a plain model whose schema holds every rule
 * that blocks saving (the same rules the API enforces, access-admin.util.ts);
 * the first broken one shows next to the save button. The model resets on
 * explicit actions only — opening a role, a fresh copy after a save. A stale
 * `version` on save gives the conflict banner with a reload. Lists load
 * through resources and all page state is signals, so the page needs neither
 * zone.js nor manual change detection.
 */

import {
  Component,
  DOCUMENT,
  ElementRef,
  Injector,
  afterNextRender,
  computed,
  inject,
  linkedSignal,
  resource,
  signal,
  viewChild,
} from '@angular/core';
import { FormField, disabled, form, readonly, validate } from '@angular/forms/signals';
import { TranslocoPipe } from '@jsverse/transloco';
import {
  ACCESS_MAX_CUSTOM_ROLES,
  type AccessExport,
  type AccessImportResult,
  type AccessImportRoleChange,
  type AccessPreviewRequest,
  type AccessRole,
  type AccessRoleKind,
  type AccessRoleNotice,
  type AccessStatusResponse,
  type UpsertAccessRoleRequest,
} from '@polder-ai/shared-types';

import { ConfirmDialogComponent } from '../../components/confirm-dialog.component';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { LanguageService } from '../../i18n/language.service';
import { AGENT_REGISTRY } from '../../services/access.util';
import { AdminAccessError, AdminAccessService } from '../../services/admin-access.service';
import { onGatewayReconnect } from '../../services/gateway-reconnect.util';
import {
  type RoleRuleContext,
  descriptionError,
  downloadJson,
  exportFileName,
  groupNameError,
  importChangeLines,
  labelError,
  noticeText,
  parseImportText,
  prefixList,
  rawText,
  renderText,
  roleName,
  sourceOptionLabel,
  sourcesError,
} from './access-admin.util';
import { AccessPreviewComponent } from './access-preview.component';
import { CodeTextComponent } from './code-text.component';
import {
  errorDetail,
  firstError,
  injectTranslate,
  lastLoaded,
  loadFailure,
  reloadFailed,
  scrollPageTopIntoView,
} from './admin.util';

/** The form model: a role as the admin edits it. */
interface RoleModel {
  groupName: string;
  label: string;
  description: string;
  enabled: boolean;
  /** Strings, not AgentSource: a stored role can name an agent that is no longer configured. */
  sources: string[];
  features: { localChat: boolean; documents: boolean };
}

/** The open form: which kind of role, and the stored role (null for a new custom role). */
interface Opened {
  kind: AccessRoleKind;
  role: AccessRole | null;
}

/** The dry run of a chosen import file, waiting for "Apply". */
interface PendingImport {
  fileName: string;
  data: AccessExport;
  result: AccessImportResult;
}

const KIND_ORDER: Readonly<Record<AccessRoleKind, number>> = { admin: 0, default: 1, custom: 2 };

function blankRole(): RoleModel {
  return {
    groupName: '',
    label: '',
    description: '',
    enabled: true,
    sources: [],
    features: { localChat: true, documents: false },
  };
}

function toModel(opened: Opened | null): RoleModel {
  const role = opened?.role;
  if (!role) return blankRole();
  const r = structuredClone(role);
  return {
    groupName: r.groupName ?? '',
    label: r.label,
    description: r.description,
    enabled: r.enabled,
    sources: r.sources === 'all' ? [] : [...r.sources],
    features: { localChat: r.features.localChat, documents: r.features.documents },
  };
}

function byLabel(locale: string): (a: AccessRole, b: AccessRole) => number {
  return (a, b) =>
    KIND_ORDER[a.kind] - KIND_ORDER[b.kind] ||
    a.label.localeCompare(b.label, locale, { sensitivity: 'base' });
}

@Component({
  selector: 'pl-access-roles',
  imports: [
    FormField,
    TranslocoPipe,
    I18nTextPipe,
    ConfirmDialogComponent,
    AccessPreviewComponent,
    CodeTextComponent,
  ],
  template: `
    <div class="page">
      <div class="page-head">
        <!-- tabindex="-1": where focus goes after a delete. -->
        <h1 tabindex="-1">{{ 'admin.roles.title' | transloco }}</h1>
        <div class="head-actions">
          <button type="button" class="pl-btn" (click)="openPreview(null)">
            {{ 'admin.roles.viewEffectMore' | transloco }}
          </button>
          <button
            type="button"
            class="pl-btn pl-btn--primary"
            (click)="startNew()"
            [disabled]="atRoleLimit()"
            [title]="
              atRoleLimit() ? ('admin.roles.limit' | transloco: { max: maxCustomRoles }) : ''
            "
          >
            {{ 'admin.roles.new' | transloco }}
          </button>
        </div>
      </div>

      @if (accessDisabled()) {
        <div class="banner banner-warn" data-testid="access-disabled">
          <pl-code-text [text]="'admin.common.accessDisabled' | transloco" />
        </div>
      }
      @if (error(); as message) {
        <div class="banner banner-error" role="alert">{{ message | plText }}</div>
      }
      @if (conflict()) {
        <div
          class="banner banner-error banner-conflict"
          role="alert"
          data-testid="version-conflict"
        >
          <span>{{ 'admin.roles.conflict' | transloco }}</span>
          <button type="button" class="pl-btn" (click)="reloadOpenRole()">
            {{ 'admin.roles.reload' | transloco }}
          </button>
        </div>
      }
      @if (info(); as message) {
        <div class="banner banner-info">{{ message | plText }}</div>
      }
      @if (notices().length > 0) {
        <ul class="banner banner-info notices" data-testid="save-notices">
          @for (n of notices(); track $index) {
            <li>{{ n | plText }}</li>
          }
        </ul>
      }

      @if (pendingImport(); as imp) {
        <section class="panel" aria-labelledby="access-import-title" data-testid="import-preview">
          <h2 id="access-import-title">{{ 'admin.roles.import.title' | transloco }}</h2>
          <p class="hint">
            <pl-code-text [text]="'admin.roles.import.hint' | transloco: { file: imp.fileName }" />
          </p>
          @if (importIsEmpty()) {
            <p data-testid="import-nothing">{{ 'admin.roles.import.nothing' | transloco }}</p>
          }
          @for (c of imp.result.roles; track $index) {
            <div class="change" [class.change-delete]="c.change === 'delete'">
              <strong>{{
                'admin.roles.import.change'
                  | transloco: { change: changeLabel(c), label: changedRoleName(c) }
              }}</strong>
              <ul>
                @for (line of importLines(c); track $index) {
                  <li>{{ line }}</li>
                }
              </ul>
            </div>
          }
          <p class="hint">
            {{ 'admin.roles.import.unchanged' | transloco: { count: imp.result.unchangedRoles } }}
          </p>
          @if (imp.result.notices.length > 0) {
            <ul class="hint">
              @for (n of imp.result.notices; track $index) {
                <li>{{ notice(n) | plText }}</li>
              }
            </ul>
          }
          <div class="form-actions">
            <span class="spacer"></span>
            <button type="button" class="pl-btn" (click)="cancelImport()">
              {{ 'common.actions.cancel' | transloco }}
            </button>
            @if (!importIsEmpty()) {
              <button
                type="button"
                class="pl-btn pl-btn--primary"
                (click)="applyImport()"
                [disabled]="importing()"
              >
                {{
                  (importing() ? 'admin.roles.import.applying' : 'admin.roles.import.apply')
                    | transloco
                }}
              </button>
            }
          </div>
        </section>
      }

      @if (previewOpen()) {
        <pl-access-preview
          [roles]="roles()"
          [status]="status()"
          [preset]="previewPreset()"
          (close)="closePreview()"
        />
      }

      <div class="split" [class.open]="opened() !== null">
        <!-- master -->
        <aside class="list">
          <div class="list-head">
            <button type="button" class="pl-btn pl-btn--sm" (click)="exportPolicy()">
              {{ 'admin.roles.list.export' | transloco }}
            </button>
            <button type="button" class="pl-btn pl-btn--sm" (click)="importInput.click()">
              {{ 'admin.roles.list.import' | transloco }}
            </button>
            <input
              #importInput
              type="file"
              accept="application/json,.json"
              class="visually-hidden"
              tabindex="-1"
              [attr.aria-label]="'admin.roles.list.fileLabel' | transloco"
              (change)="onImportFile(importInput)"
            />
          </div>
          @if (loading() && roles().length === 0) {
            <p class="muted">{{ 'admin.common.loading' | transloco }}</p>
          }
          @for (r of roles(); track r.id) {
            <!-- A click anywhere on the row opens the role; label and meta are
                 its button, so the keyboard reaches it too. -->
            <div class="row" [class.selected]="isOpen(r)" (click)="open(r)">
              <button
                type="button"
                class="row-main"
                [attr.aria-current]="isOpen(r) ? 'true' : null"
              >
                <span class="row-name">
                  {{ roleLabel(r) }}
                  @if (r.kind === 'admin') {
                    <svg
                      class="lock"
                      role="img"
                      [attr.aria-label]="'admin.roles.locked' | transloco"
                      viewBox="0 0 24 24"
                      width="12"
                      height="12"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                    >
                      <rect x="4" y="11" width="16" height="10" rx="2" />
                      <path d="M8 11V7a4 4 0 0 1 8 0v4" />
                    </svg>
                  }
                </span>
                @if (r.kind === 'default') {
                  <span class="row-meta">
                    <pl-code-text
                      [text]="
                        'admin.roles.list.members' | transloco: { group: requiredGroupName() }
                      "
                    />
                  </span>
                } @else {
                  <code class="row-group mono">{{
                    r.kind === 'admin' ? adminGroupName() : r.groupName
                  }}</code>
                }
                <span class="badges">
                  <span class="badge">{{ sourcesBadge(r) }}</span>
                  @if (r.features.documents) {
                    <span class="badge">{{ 'admin.roles.list.documents' | transloco }}</span>
                  }
                  @if (!r.enabled) {
                    <span class="badge badge-off">{{
                      'admin.roles.list.inactive' | transloco
                    }}</span>
                  }
                </span>
              </button>
            </div>
          }
        </aside>

        <!-- detail -->
        <section class="detail">
          @if (opened(); as ed) {
            @let role = roleForm().value();
            <div class="form-head">
              <h2>
                {{ ed.role ? roleLabel(ed.role) : ('admin.roles.newTitle' | transloco) }}
                @if (ed.kind === 'admin') {
                  <svg
                    class="lock"
                    role="img"
                    [attr.aria-label]="'admin.roles.locked' | transloco"
                    viewBox="0 0 24 24"
                    width="14"
                    height="14"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="2"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  >
                    <rect x="4" y="11" width="16" height="10" rx="2" />
                    <path d="M8 11V7a4 4 0 0 1 8 0v4" />
                  </svg>
                }
              </h2>
              <button type="button" class="link" (click)="closeForm()">
                {{ 'common.actions.close' | transloco }}
              </button>
            </div>
            @if (ed.kind === 'admin') {
              <p class="hint" data-testid="system-hint">
                <pl-code-text [text]="'admin.roles.hint.admin' | transloco" />
              </p>
            } @else if (ed.kind === 'default') {
              <p class="hint" data-testid="system-hint">
                <pl-code-text
                  [text]="'admin.roles.hint.default' | transloco: { group: requiredGroupName() }"
                />
              </p>
            }

            <fieldset class="block">
              <legend>{{ 'admin.roles.form.binding' | transloco }}</legend>
              @if (ed.kind === 'custom') {
                <label class="field">
                  <span>{{ 'admin.roles.form.group' | transloco }}</span>
                  <input
                    type="text"
                    class="pl-input mono"
                    [formField]="roleForm.groupName"
                    [attr.placeholder]="'admin.roles.form.groupPlaceholder' | transloco"
                  />
                </label>
                <p class="hint field-hint">
                  <pl-code-text
                    [text]="'admin.roles.form.groupHint' | transloco: { prefixes: prefixes() }"
                  />
                </p>
              } @else {
                <div class="field">
                  <span>{{ 'admin.roles.form.group' | transloco }}</span>
                  <span class="fixed">
                    @if (ed.kind === 'admin') {
                      <pl-code-text
                        [text]="
                          'admin.roles.form.groupFixedAdmin'
                            | transloco: { group: adminGroupName() }
                        "
                      />
                    } @else {
                      <pl-code-text
                        [text]="
                          'admin.roles.form.groupFixedDefault'
                            | transloco: { group: requiredGroupName() }
                        "
                      />
                    }
                  </span>
                </div>
              }
              <label class="field">
                <span>{{ 'admin.roles.form.label' | transloco }}</span>
                <input
                  type="text"
                  class="pl-input"
                  [formField]="roleForm.label"
                  [attr.placeholder]="'admin.roles.form.labelPlaceholder' | transloco"
                />
              </label>
              <label class="field field-top">
                <span>{{ 'admin.roles.form.description' | transloco }}</span>
                <textarea
                  class="pl-input"
                  rows="2"
                  [formField]="roleForm.description"
                  [attr.placeholder]="'admin.roles.form.descriptionPlaceholder' | transloco"
                ></textarea>
              </label>
              <div class="field">
                <span>{{ 'admin.roles.form.active' | transloco }}</span>
                <div
                  class="seg"
                  role="group"
                  [attr.aria-label]="'admin.roles.form.active' | transloco"
                >
                  <button
                    type="button"
                    [class.active]="role.enabled"
                    [attr.aria-pressed]="role.enabled"
                    [disabled]="ed.kind !== 'custom'"
                    (click)="roleForm.enabled().value.set(true)"
                  >
                    {{ 'admin.roles.form.on' | transloco }}
                  </button>
                  <button
                    type="button"
                    [class.active]="!role.enabled"
                    [attr.aria-pressed]="!role.enabled"
                    [disabled]="ed.kind !== 'custom'"
                    (click)="roleForm.enabled().value.set(false)"
                  >
                    {{ 'admin.roles.form.off' | transloco }}
                  </button>
                </div>
              </div>
            </fieldset>

            <fieldset class="block">
              <legend>{{ 'admin.roles.form.sources' | transloco }}</legend>
              @if (ed.kind === 'admin') {
                <p class="fixed">
                  {{ 'admin.roles.form.allSourcesFixed' | transloco }}
                  <span class="hint">{{ 'admin.roles.fixed' | transloco }}</span>
                </p>
              } @else {
                <div class="checks">
                  @for (s of sourceOptions(); track s.value) {
                    <label class="check">
                      <input
                        type="checkbox"
                        [checked]="role.sources.includes(s.value)"
                        (change)="toggleSource(s.value)"
                      />
                      <span>
                        {{ s.label }}
                        @if (!s.configured) {
                          <span class="hint bad">{{
                            'admin.roles.form.notConfigured' | transloco
                          }}</span>
                        }
                      </span>
                    </label>
                  }
                </div>
              }
            </fieldset>

            <fieldset class="block">
              <legend>{{ 'admin.roles.form.features' | transloco }}</legend>
              <div class="checks">
                <label class="check">
                  <input type="checkbox" [formField]="roleForm.features.localChat" />
                  <span>{{ 'admin.features.localChat' | transloco }}</span>
                </label>
                <label class="check">
                  <input type="checkbox" [formField]="roleForm.features.documents" />
                  <span>{{ 'admin.features.documents' | transloco }}</span>
                </label>
              </div>
              @if (ed.kind === 'admin') {
                <p class="hint">{{ 'admin.roles.form.featuresFixed' | transloco }}</p>
              }
            </fieldset>

            @if (saveBlockedReason(); as reason) {
              <p class="hint bad" data-testid="save-blocked">{{ reason }}</p>
            }

            <div class="form-actions">
              @if (ed.kind === 'custom' && ed.role) {
                <button type="button" class="link danger" (click)="askDelete()">
                  {{ 'admin.roles.form.delete' | transloco }}
                </button>
              }
              <span class="spacer"></span>
              <button
                type="button"
                class="pl-btn"
                (click)="openPreview(ed)"
                [disabled]="!ed.role"
                [title]="
                  (ed.role ? 'admin.roles.form.previewSaved' : 'admin.roles.form.previewSaveFirst')
                    | transloco
                "
              >
                {{ 'admin.roles.viewEffect' | transloco }}
              </button>
              <!-- The Administrator is fixed: nothing to save. -->
              @if (ed.kind !== 'admin') {
                <button type="button" class="pl-btn" (click)="cancelEdit()">
                  {{ 'common.actions.cancel' | transloco }}
                </button>
                <button
                  type="button"
                  class="pl-btn pl-btn--primary"
                  (click)="save()"
                  [disabled]="saving() || saveBlockedReason() !== null"
                  [title]="saveBlockedReason() ?? ''"
                >
                  {{ (saving() ? 'admin.roles.form.saving' : 'admin.roles.form.save') | transloco }}
                </button>
              }
            </div>
          } @else {
            <p class="muted detail-empty">{{ 'admin.roles.empty' | transloco }}</p>
          }
        </section>
      </div>
    </div>

    <pl-confirm-dialog
      [open]="confirmDelete() !== null"
      [title]="'admin.roles.confirm.title' | transloco"
      [message]="deleteMessage()"
      [confirmLabel]="'admin.roles.confirm.confirm' | transloco"
      [cancelLabel]="'common.actions.cancel' | transloco"
      [danger]="true"
      (confirm)="doDelete()"
      (cancel)="confirmDelete.set(null)"
    />
  `,
  styles: [
    `
      /* On a phone, opening a form scrolls the page top into view; keep the
         admin content's 16 px top padding above it. */
      :host {
        display: block;
        scroll-margin-top: 16px;
      }
      .page {
        max-width: 1100px;
      }
      .page-head {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        flex-wrap: wrap;
        margin-bottom: 12px;
      }
      .head-actions {
        display: flex;
        gap: 8px;
        flex-wrap: wrap;
      }
      h1 {
        font-size: 1.1rem;
        margin: 0;
      }
      .mono {
        font-family: var(--pl-font-mono);
        font-size: 0.78rem;
      }
      code {
        font-family: var(--pl-font-mono);
        font-size: 0.78rem;
      }
      .split {
        display: flex;
        gap: 20px;
        align-items: flex-start;
      }
      .list {
        width: 320px;
        flex-shrink: 0;
        display: flex;
        flex-direction: column;
        gap: 4px;
      }
      .list-head {
        display: flex;
        gap: 6px;
        margin-bottom: 4px;
      }
      .detail {
        flex: 1;
        min-width: 0;
      }
      .detail-empty {
        padding-top: 24px;
      }
      .row {
        display: flex;
        align-items: center;
        gap: 10px;
        padding: 8px 10px;
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        cursor: pointer;
      }
      .row:hover {
        background: var(--pl-hover);
      }
      .row.selected {
        background: var(--pl-bg-muted);
      }
      button.row-main {
        flex: 1;
        min-width: 0;
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        gap: 2px;
        padding: 0;
        border: 0;
        border-radius: 4px;
        background: none;
        color: inherit;
        font: inherit;
        text-align: left;
        cursor: pointer;
      }
      .row-name {
        font-size: 0.88rem;
        color: var(--pl-fg);
        display: inline-flex;
        align-items: center;
        gap: 6px;
        max-width: 100%;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }
      .row-group,
      .row-meta {
        font-size: 0.76rem;
        color: var(--pl-fg-muted);
        max-width: 100%;
        overflow-wrap: anywhere;
      }
      .lock {
        color: var(--pl-fg-muted);
        flex-shrink: 0;
      }
      .badges {
        display: flex;
        flex-wrap: wrap;
        gap: 4px;
        margin-top: 2px;
      }
      .badge {
        font-size: 0.7rem;
        padding: 1px 6px;
        border-radius: 10px;
        border: 1px solid var(--pl-border);
        color: var(--pl-fg-muted);
      }
      .badge-off {
        border-style: dashed;
      }
      /* min-width: a fieldset never shrinks below its content otherwise. */
      .block {
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        padding: 12px 14px;
        margin: 0 0 14px;
        min-width: 0;
      }
      legend {
        font-size: 0.8rem;
        color: var(--pl-fg-muted);
        padding: 0 6px;
      }
      .field {
        display: flex;
        align-items: center;
        gap: 12px;
        margin: 8px 0;
      }
      .field > span:first-child {
        width: 150px;
        flex-shrink: 0;
        font-size: 0.82rem;
        color: var(--pl-fg-muted);
      }
      .field-top {
        align-items: flex-start;
      }
      .field-hint {
        margin-left: 162px;
      }
      .fixed {
        font-size: 0.84rem;
        margin: 4px 0;
      }
      input[type='text'],
      textarea {
        flex: 1;
      }
      input[readonly],
      textarea[readonly] {
        background: var(--pl-bg-muted);
        color: var(--pl-fg-muted);
      }
      .checks {
        display: flex;
        flex-wrap: wrap;
        gap: 4px 18px;
      }
      .check {
        display: flex;
        align-items: center;
        gap: 8px;
        font-size: 0.84rem;
        margin: 4px 0;
      }
      /* Segmented choices: .active shows the choice, aria-pressed tells screen readers. */
      .seg {
        display: inline-flex;
        border: 1px solid var(--pl-border);
        border-radius: 6px;
        overflow: hidden;
      }
      .seg button {
        background: transparent;
        border: none;
        color: var(--pl-fg-muted);
        padding: 5px 10px;
        cursor: pointer;
        font-size: 0.8rem;
        border-right: 1px solid var(--pl-border);
      }
      .seg button:last-child {
        border-right: none;
      }
      .seg button.active {
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
      }
      .seg button:disabled {
        cursor: default;
        opacity: 0.6;
      }
      .seg button:focus-visible {
        outline-offset: -2px;
      }
      .hint {
        font-size: 0.76rem;
        color: var(--pl-fg-muted);
        margin: 4px 0;
      }
      .hint.bad,
      .bad {
        color: var(--pl-danger);
      }
      .muted {
        color: var(--pl-fg-muted);
        font-size: 0.84rem;
      }
      .form-head {
        display: flex;
        align-items: center;
        justify-content: space-between;
        margin-bottom: 8px;
      }
      .form-head h2 {
        font-size: 0.98rem;
        margin: 0;
        display: inline-flex;
        align-items: center;
        gap: 6px;
      }
      .form-actions {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        justify-content: flex-end;
        gap: 10px;
      }
      .spacer {
        flex: 1;
      }
      .link {
        background: none;
        border: none;
        color: var(--pl-fg-muted);
        cursor: pointer;
        font-size: 0.8rem;
        padding: 0;
      }
      .link:hover {
        color: var(--pl-fg);
      }
      .link.danger {
        color: var(--pl-danger);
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
      .banner-conflict {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        flex-wrap: wrap;
      }
      .banner-info {
        background: var(--pl-bg-muted);
        color: var(--pl-fg-muted);
      }
      .banner-warn {
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
        border: 1px solid var(--pl-border);
      }
      .notices {
        list-style: none;
      }
      .notices li + li {
        margin-top: 4px;
      }
      .panel {
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        padding: 12px 14px;
        margin-bottom: 16px;
      }
      .panel h2 {
        font-size: 0.98rem;
        margin: 0 0 4px;
      }
      .change {
        font-size: 0.82rem;
        margin: 8px 0;
      }
      .change ul {
        margin: 4px 0 0;
        padding-left: 18px;
        color: var(--pl-fg-muted);
      }
      .change-delete strong {
        color: var(--pl-danger);
      }
      .visually-hidden {
        position: absolute;
        width: 1px;
        height: 1px;
        overflow: hidden;
        clip: rect(0 0 0 0);
        white-space: nowrap;
      }
      /* Up to 800 px the list and the form take turns: an open role replaces
         the list, and Close brings the list back. */
      @media (max-width: 800px) {
        .split {
          flex-direction: column;
          align-items: stretch;
        }
        .list {
          width: auto;
        }
        .split.open .list,
        .split:not(.open) .detail {
          display: none;
        }
      }
      /* Phones: labels above their controls. */
      @media (max-width: 560px) {
        .field {
          flex-wrap: wrap;
          gap: 4px 8px;
        }
        .field > span:first-child {
          width: 100%;
        }
        .field-hint {
          margin-left: 0;
        }
      }
    `,
  ],
})
export class AccessRolesPageComponent {
  private readonly svc = inject(AdminAccessService);
  /** Display names of the enabled agents (capabilities); the checkboxes follow `status().agents`. */
  private readonly agents = inject(AGENT_REGISTRY);
  private readonly host = inject<ElementRef<HTMLElement>>(ElementRef);
  private readonly injector = inject(Injector);
  private readonly document = inject(DOCUMENT);
  private readonly tr = injectTranslate();
  private readonly language = inject(LanguageService);

  protected readonly maxCustomRoles = ACCESS_MAX_CUSTOM_ROLES;
  private readonly previewPanel = viewChild(AccessPreviewComponent, { read: ElementRef });

  // ---- data ------------------------------------------------------------ #
  private readonly statusRes = resource({ loader: () => this.svc.status() });
  protected readonly status = lastLoaded<AccessStatusResponse | null>(this.statusRes, null);
  protected readonly accessDisabled = computed(() => this.status()?.enabled === false);

  private readonly rolesRes = resource({ loader: () => this.svc.listRoles() });
  private readonly loadedRoles = lastLoaded(this.rolesRes, []);
  /** System roles first, then the custom roles by label. */
  protected readonly roles = computed(() =>
    [...this.loadedRoles()].sort(byLabel(this.language.lang())),
  );
  protected readonly loading = this.rolesRes.isLoading;

  protected readonly requiredGroupName = computed(
    () => this.status()?.requiredGroup ?? this.tr('admin.roles.baseGroupFallback'),
  );
  protected readonly adminGroupName = computed(() => this.status()?.adminGroup ?? '—');
  protected readonly prefixes = computed(() =>
    renderText(this.tr, prefixList(this.status()?.roleGroupPrefixes ?? [])),
  );
  protected readonly atRoleLimit = computed(
    () => this.roles().filter((r) => r.kind === 'custom').length >= ACCESS_MAX_CUSTOM_ROLES,
  );

  // ---- page state ------------------------------------------------------ #
  /** The banner: a failed load, or the last action's failure. */
  protected readonly error = linkedSignal<I18nText | null>(() => {
    const status = loadFailure(this.statusRes);
    return (
      loadFailure(this.rolesRes) ??
      (status ? i18nText('admin.common.settingsFailed', { reason: status }) : null)
    );
  });
  protected readonly info = signal<I18nText | null>(null);
  /** The non-blocking remarks of the last save or import. */
  protected readonly notices = signal<I18nText[]>([]);
  /** The last save hit a stale version (409 version_conflict). */
  protected readonly conflict = signal(false);
  protected readonly saving = signal(false);
  protected readonly confirmDelete = signal<AccessRole | null>(null);

  protected readonly previewOpen = signal(false);
  protected readonly previewPreset = signal<AccessPreviewRequest | null>(null);

  protected readonly pendingImport = signal<PendingImport | null>(null);
  protected readonly importing = signal(false);

  // ---- form ------------------------------------------------------------ #
  /** The open form; a new object for every (re)open, which resets the model. */
  protected readonly opened = signal<Opened | null>(null);
  private readonly kind = computed(() => this.opened()?.kind ?? null);

  private readonly model = linkedSignal<Opened | null, RoleModel>({
    source: this.opened,
    computation: (opened) => toModel(opened),
  });

  /** What the uniqueness and binding rules compare against; null until the status loaded. */
  private readonly ruleContext = computed<RoleRuleContext | null>(() => {
    const status = this.status();
    if (!status) return null;
    const id = this.opened()?.role?.id ?? null;
    return { status, others: this.roles().filter((r) => r.id !== id) };
  });

  /**
   * Every rule that blocks saving, as the API enforces it. System roles are
   * locked here too: the admin role keeps its label, description and
   * functions (read-only / disabled).
   */
  protected readonly roleForm = form(this.model, (role) => {
    const isAdmin = (): boolean => this.kind() === 'admin';
    validate(role.groupName, ({ value }) => {
      const ctx = this.ruleContext();
      return this.rule(this.kind() === 'custom' && ctx ? groupNameError(value(), ctx) : null);
    });
    validate(role.label, ({ value }) => {
      const ctx = this.ruleContext();
      return this.rule(!isAdmin() && ctx ? labelError(value(), ctx) : null);
    });
    validate(role.description, ({ value }) =>
      this.rule(isAdmin() ? null : descriptionError(value())),
    );
    validate(role.sources, ({ value, valueOf }) => {
      const agents = this.status()?.agents;
      // A grant the stored role holds may stay while its agent is off, as the API allows.
      const stored = this.opened()?.role?.sources;
      return this.rule(
        !isAdmin() && agents
          ? sourcesError(
              value(),
              valueOf(role.features.localChat),
              agents,
              this.agents(),
              Array.isArray(stored) ? stored : [],
            )
          : null,
      );
    });
    readonly(role.label, { when: isAdmin });
    readonly(role.description, { when: isAdmin });
    disabled(role.features.localChat, { when: isAdmin });
    disabled(role.features.documents, { when: isAdmin });
  });

  /** The first rule the form breaks, in the order the form shows the fields. */
  protected readonly saveBlockedReason = computed(() => {
    if (!this.opened()) return null;
    if (!this.status()) return this.tr('admin.rules.settingsNotLoaded');
    const f = this.roleForm;
    return (
      firstError(f.groupName) ??
      firstError(f.label) ??
      firstError(f.description) ??
      firstError(f.sources) ??
      null
    );
  });

  /** Checkboxes for the configured agents, plus any agent the role names that is no longer configured. */
  protected readonly sourceOptions = computed(() => {
    const agents: readonly string[] = this.status()?.agents ?? [];
    const extra = this.model().sources.filter((s) => !agents.includes(s));
    return [...agents, ...extra].map((value) => ({
      value,
      label: sourceOptionLabel(this.tr, value, this.agents()),
      configured: agents.includes(value),
    }));
  });

  protected readonly deleteMessage = computed(() => {
    const role = this.confirmDelete();
    if (!role) return '';
    return this.tr('admin.roles.confirm.message', {
      label: role.label,
      group: role.groupName ?? '',
      requiredGroup: this.requiredGroupName(),
    });
  });

  protected readonly importIsEmpty = computed(() => {
    const result = this.pendingImport()?.result;
    return !!result && result.roles.length === 0;
  });

  constructor() {
    // What failed to load while the gateway was down loads again once the
    // connectivity poll finds the gateway back.
    onGatewayReconnect(() => reloadFailed(this.statusRes, this.rolesRes));
  }

  // ---- list ------------------------------------------------------------ #
  protected isOpen(role: AccessRole): boolean {
    return this.opened()?.role?.id === role.id;
  }

  protected sourcesBadge(role: AccessRole): string {
    if (role.sources === 'all') return this.tr('admin.roles.list.allSources');
    const n = role.sources.length;
    return n === 1
      ? this.tr('admin.roles.list.oneSource')
      : this.tr('admin.roles.list.nSources', { count: n });
  }

  /** A role's name as shown: system roles by their kind, custom roles by their label. */
  protected roleLabel(role: AccessRole): string {
    return roleName(this.tr, role);
  }

  /** The name of the role an import change is about. */
  protected changedRoleName(change: AccessImportRoleChange): string {
    return roleName(this.tr, change);
  }

  /** Re-fetch the list; like every successful action this clears the banner. */
  private reloadRoles(): void {
    this.error.set(null);
    this.rolesRes.reload();
  }

  // ---- form ------------------------------------------------------------ #
  protected startNew(): void {
    this.clearMessages();
    this.opened.set({ kind: 'custom', role: null });
    scrollPageTopIntoView(this.host, this.injector);
  }

  /** A click on a list row: open that role, from the top of the page on a phone. */
  protected open(role: AccessRole): void {
    this.clearMessages();
    this.show(role);
    scrollPageTopIntoView(this.host, this.injector);
  }

  /** Puts `role` in the form, as stored. */
  private show(role: AccessRole): void {
    this.conflict.set(false);
    this.opened.set({ kind: role.kind, role });
  }

  protected closeForm(): void {
    this.conflict.set(false);
    this.opened.set(null);
  }

  /** Cancel: an existing role goes back to its stored version, a new one closes. */
  protected cancelEdit(): void {
    const opened = this.opened();
    if (opened?.role) this.show(opened.role);
    else this.closeForm();
  }

  private clearMessages(): void {
    this.info.set(null);
    this.notices.set([]);
    this.conflict.set(false);
  }

  protected toggleSource(source: string): void {
    this.roleForm
      .sources()
      .value.update((sources) =>
        sources.includes(source) ? sources.filter((s) => s !== source) : [...sources, source],
      );
  }

  // ---- actions --------------------------------------------------------- #
  /** The form as the API takes it: trimmed texts and the fixed parts of system roles. */
  private toRequest(opened: Opened): UpsertAccessRoleRequest {
    const m = this.model();
    const kind = opened.kind;
    return {
      groupName: kind === 'custom' ? m.groupName.trim() : null,
      label: m.label.trim(),
      description: m.description.trim(),
      enabled: kind === 'custom' ? m.enabled : true,
      // In checkbox order: the registry's agents (status().agents), then any no longer enabled.
      sources:
        kind === 'admin'
          ? 'all'
          : this.sourceOptions()
              .map((o) => o.value)
              .filter((s) => m.sources.includes(s)),
      features: kind === 'admin' ? { localChat: true, documents: true } : { ...m.features },
    };
  }

  protected async save(): Promise<void> {
    const opened = this.opened();
    if (!opened || opened.kind === 'admin' || this.saveBlockedReason() !== null) return;
    const body = this.toRequest(opened);
    this.saving.set(true);
    this.error.set(null);
    this.clearMessages();
    try {
      const saved = opened.role
        ? await this.svc.updateRole(opened.role.id, { ...body, version: opened.role.version })
        : await this.svc.createRole(body);
      this.info.set(
        opened.role
          ? i18nText('admin.roles.message.saved')
          : i18nText('admin.roles.message.created', { label: rawText(saved.role.label) }),
      );
      this.notices.set(saved.notices.map((n) => this.notice(n)));
      this.reloadRoles();
      this.show(saved.role);
    } catch (err) {
      if (err instanceof AdminAccessError && err.code === 'version_conflict') {
        this.conflict.set(true);
      } else {
        this.error.set(errorDetail(err));
      }
    } finally {
      this.saving.set(false);
    }
  }

  /** "Reload role": the stored version replaces the edits that conflicted. */
  protected async reloadOpenRole(): Promise<void> {
    const id = this.opened()?.role?.id;
    if (!id) return;
    try {
      const fresh = await this.svc.getRole(id);
      this.show(fresh);
      this.info.set(i18nText('admin.roles.message.reloaded'));
      this.reloadRoles();
    } catch (err) {
      this.conflict.set(false);
      if (err instanceof AdminAccessError && err.code === 'not_found') {
        this.opened.set(null);
        this.info.set(i18nText('admin.roles.message.gone'));
        this.reloadRoles();
      } else {
        this.error.set(errorDetail(err));
      }
    }
  }

  protected askDelete(): void {
    const role = this.opened()?.role;
    if (role?.kind === 'custom') this.confirmDelete.set(role);
  }

  protected async doDelete(): Promise<void> {
    const role = this.confirmDelete();
    this.confirmDelete.set(null);
    if (!role) return;
    this.clearMessages();
    try {
      await this.svc.deleteRole(role.id);
      if (this.isOpen(role)) {
        this.opened.set(null);
        // The form, and the button that had focus, are gone: keep the
        // keyboard user on the page instead of dropping focus on <body>.
        afterNextRender(() => this.host.nativeElement.querySelector<HTMLElement>('h1')?.focus(), {
          injector: this.injector,
        });
      }
      this.info.set(i18nText('admin.roles.message.deleted', { label: rawText(role.label) }));
      this.reloadRoles();
    } catch (err) {
      this.error.set(errorDetail(err));
    }
  }

  // ---- preview ----------------------------------------------------------- #
  /** Opens the preview panel: empty from the page head, preset with a role from its form. */
  protected openPreview(opened: Opened | null): void {
    this.previewPreset.set(opened ? presetFor(opened) : null);
    this.previewOpen.set(true);
    afterNextRender(() => this.previewPanel()?.nativeElement.scrollIntoView?.({ block: 'start' }), {
      injector: this.injector,
    });
  }

  protected closePreview(): void {
    this.previewOpen.set(false);
    this.previewPreset.set(null);
  }

  // ---- export / import ----------------------------------------------------- #
  protected async exportPolicy(): Promise<void> {
    this.clearMessages();
    try {
      const data = await this.svc.exportPolicy();
      downloadJson(exportFileName(data.exportedAt), data, this.document);
      this.info.set(i18nText('admin.roles.message.exported'));
    } catch (err) {
      this.error.set(i18nText('admin.roles.message.exportFailed', { reason: errorDetail(err) }));
    }
  }

  /** A chosen file: check it, then ask the API for a dry run. Nothing changes yet. */
  protected async onImportFile(input: HTMLInputElement): Promise<void> {
    const file = input.files?.[0];
    // Cleared, so choosing the same file again fires another change.
    input.value = '';
    if (!file) return;
    this.clearMessages();
    this.pendingImport.set(null);
    const parsed = parseImportText(await file.text());
    if ('error' in parsed) {
      this.error.set(parsed.error);
      return;
    }
    try {
      const result = await this.svc.importPolicy({ dryRun: true, data: parsed.data });
      this.error.set(null);
      this.pendingImport.set({ fileName: file.name, data: parsed.data, result });
    } catch (err) {
      this.error.set(i18nText('admin.roles.message.importRejected', { reason: errorDetail(err) }));
    }
  }

  protected cancelImport(): void {
    this.pendingImport.set(null);
  }

  protected async applyImport(): Promise<void> {
    const pending = this.pendingImport();
    if (!pending) return;
    this.importing.set(true);
    this.clearMessages();
    try {
      const result = await this.svc.importPolicy({ dryRun: false, data: pending.data });
      this.pendingImport.set(null);
      // Roles may be gone or changed underneath the form.
      this.opened.set(null);
      this.info.set(i18nText('admin.roles.message.importApplied', { count: result.roles.length }));
      this.notices.set(result.notices.map((n) => this.notice(n)));
      this.reloadRoles();
    } catch (err) {
      this.error.set(i18nText('admin.roles.message.importFailed', { reason: errorDetail(err) }));
    } finally {
      this.importing.set(false);
    }
  }

  protected changeLabel(change: AccessImportRoleChange): string {
    return this.tr(`admin.roles.import.${change.change}`);
  }

  protected importLines(change: AccessImportRoleChange): string[] {
    return importChangeLines(change, this.tr, this.agents());
  }

  protected notice(notice: AccessRoleNotice): I18nText {
    return noticeText(notice);
  }

  /** A rule's message as a Signal Forms error, in the active language. */
  private rule(message: I18nText | null): { kind: string; message: string } | null {
    return message ? { kind: 'rule', message: renderText(this.tr, message) } : null;
  }
}

/** "View effect" on a role: a member of just that role's group (system roles via their membership). */
function presetFor(opened: Opened): AccessPreviewRequest {
  switch (opened.kind) {
    case 'admin':
      return { roleIds: [], groups: [], inRequiredGroup: false, inAdminGroup: true };
    case 'default':
      return { roleIds: [], groups: [], inRequiredGroup: true, inAdminGroup: false };
    case 'custom':
      return {
        roleIds: opened.role ? [opened.role.id] : [],
        groups: [],
        inRequiredGroup: false,
        inAdminGroup: false,
      };
  }
}
