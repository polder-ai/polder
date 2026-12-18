/**
 * AccessPreviewComponent — "What may role X do / what does someone with
 * groups Y get?" on the Roles page.
 *
 * The admin picks roles, types free group names and ticks membership of the
 * base group and the admin group; POST /api/access-admin/preview answers with
 * what the same resolver as enforcement would grant, and per part which role
 * supplies it (provenance). It describes the STORED roles: unsaved edits in
 * the role form are not part of it.
 *
 * "View effect" on a role opens the panel with a preset (`preset`); the
 * form then takes the preset over and the preview runs at once. The form is
 * a Signal Form over a plain model; the answer loads through a resource keyed
 * on the last submitted request, so nothing is sent until the admin asks.
 */

import { Component, computed, inject, input, linkedSignal, output, resource } from '@angular/core';
import { FormField, form } from '@angular/forms/signals';
import { TranslocoPipe } from '@jsverse/transloco';
import {
  ACCESS_FEATURES,
  type AccessPreviewRequest,
  type AccessPreviewResponse,
  type AccessRole,
  type AccessRoleRef,
  type AccessStatusResponse,
} from '@polder-ai/shared-types';

import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { AGENT_REGISTRY } from '../../services/access.util';
import { AdminAccessService } from '../../services/admin-access.service';
import { BrandingService } from '../../services/branding.service';
import { featureLabel, roleName, sourceLabel } from './access-admin.util';
import { CodeTextComponent } from './code-text.component';
import { injectTranslate, loadFailure } from './admin.util';

interface PreviewModel {
  roleIds: string[];
  groups: string[];
  inRequiredGroup: boolean;
  inAdminGroup: boolean;
}

/** One line of the answer: what, its state, and which roles supply it. */
interface ResultRow {
  key: string;
  label: string;
  state: string;
  via: string;
  /** Granted but switched off, or not granted: shown muted. */
  off: boolean;
}

function toModel(preset: AccessPreviewRequest | null): PreviewModel {
  return {
    roleIds: [...(preset?.roleIds ?? [])],
    groups: [...(preset?.groups ?? [])],
    inRequiredGroup: preset?.inRequiredGroup ?? false,
    inAdminGroup: preset?.inAdminGroup ?? false,
  };
}

@Component({
  selector: 'pl-access-preview',
  imports: [FormField, TranslocoPipe, I18nTextPipe, CodeTextComponent],
  template: `
    <section class="panel" aria-labelledby="access-preview-title">
      <div class="panel-head">
        <h2 id="access-preview-title">{{ 'admin.preview.title' | transloco }}</h2>
        <button type="button" class="link" (click)="close.emit()">
          {{ 'common.actions.close' | transloco }}
        </button>
      </div>
      <p class="hint">{{ 'admin.preview.intro' | transloco }}</p>

      <div class="panel-body">
        <div class="inputs">
          <fieldset class="block">
            <legend>{{ 'admin.preview.roles' | transloco }}</legend>
            @for (r of customRoles(); track r.id) {
              <label class="check">
                <input
                  type="checkbox"
                  [checked]="model().roleIds.includes(r.id)"
                  (change)="toggleRole(r.id)"
                />
                <span
                  >{{ r.label }} <code class="mono">{{ r.groupName }}</code>{{
                    r.enabled ? '' : ' ' + ('admin.preview.inactive' | transloco)
                  }}</span
                >
              </label>
            } @empty {
              <p class="hint">{{ 'admin.preview.noCustomRoles' | transloco }}</p>
            }
          </fieldset>

          <fieldset class="block">
            <legend>{{ 'admin.preview.groups' | transloco }}</legend>
            <div class="chips">
              @for (g of model().groups; track g) {
                <span class="chip mono"
                  >{{ g
                  }}<button
                    type="button"
                    (click)="removeGroup(g)"
                    [attr.aria-label]="'admin.preview.remove' | transloco: { group: g }"
                  >
                    ✕
                  </button></span
                >
              }
              <input
                #groupInput
                type="text"
                class="pl-input mono"
                [attr.aria-label]="'admin.preview.addGroup' | transloco"
                [attr.placeholder]="'admin.preview.groupPlaceholder' | transloco"
                (keydown.enter)="addTyped(groupInput)"
              />
            </div>
            <p class="hint">{{ 'admin.preview.addHint' | transloco }}</p>
            <label class="check">
              <input type="checkbox" [formField]="previewForm.inRequiredGroup" />
              <span
                ><pl-code-text
                  [text]="'admin.preview.memberOf' | transloco: { group: requiredGroupName() }"
                  [highlight]="true"
              /></span>
            </label>
            <label class="check">
              <input type="checkbox" [formField]="previewForm.inAdminGroup" />
              <span
                ><pl-code-text
                  [text]="'admin.preview.memberOf' | transloco: { group: adminGroupName() }"
                  [highlight]="true"
              /></span>
            </label>
          </fieldset>

          <button type="button" class="pl-btn pl-btn--primary" (click)="run(groupInput)">
            {{ 'admin.preview.run' | transloco }}
          </button>
        </div>

        <div class="result" aria-live="polite">
          @if (failure(); as message) {
            <div class="banner banner-error" role="alert">{{ message | plText }}</div>
          } @else if (loading()) {
            <p class="muted">{{ 'admin.preview.calculating' | transloco }}</p>
          } @else if (result(); as r) {
            <dl class="facts">
              <dt>{{ 'admin.preview.appAccess' | transloco }}</dt>
              <dd data-testid="preview-admission" [class.bad]="!r.admitted">
                {{ admissionText() }}
              </dd>
              <dt>{{ 'admin.preview.basis' | transloco }}</dt>
              <dd data-testid="preview-basis">{{ basisLabel() }}</dd>
              @if (r.access.roles.length > 0) {
                <dt>{{ 'admin.preview.rolesLabel' | transloco }}</dt>
                <dd data-testid="preview-roles">{{ roleNames() }}</dd>
              }
            </dl>

            @if (r.admitted) {
              <h3>{{ 'admin.preview.sources' | transloco }}</h3>
              <ul class="rows" data-testid="preview-sources">
                @for (row of sourceRows(); track row.key) {
                  <li>
                    <span class="what">{{ row.label }}</span><span class="via">{{ row.via }}</span>
                  </li>
                } @empty {
                  <li class="off">{{ 'admin.preview.noSources' | transloco }}</li>
                }
              </ul>

              <h3>{{ 'admin.preview.features' | transloco }}</h3>
              <ul class="rows" data-testid="preview-features">
                @for (row of featureRows(); track row.key) {
                  <li [class.off]="row.off">
                    <span class="what">{{ row.label }}: {{ row.state }}</span>
                    <span class="via">{{ row.via }}</span>
                  </li>
                }
              </ul>

              @if (ignoredRows().length > 0) {
                <h3>{{ 'admin.preview.ignored' | transloco }}</h3>
                <ul class="rows" data-testid="preview-ignored">
                  @for (row of ignoredRows(); track row.key) {
                    <li class="off">
                      <span class="what">{{ row.label }}: {{ row.state }}</span
                      ><span class="via">{{ row.via }}</span>
                    </li>
                  }
                </ul>
              }
            }

            @if (r.unmatchedGroups.length > 0) {
              <p class="hint bad" data-testid="preview-unmatched">
                {{
                  'admin.preview.unmatched' | transloco: { groups: r.unmatchedGroups.join(', ') }
                }}
              </p>
            }
          } @else {
            <p class="muted">{{ 'admin.preview.prompt' | transloco }}</p>
          }
        </div>
      </div>
    </section>
  `,
  styles: [
    `
      :host {
        display: block;
        scroll-margin-top: 16px;
      }
      .panel {
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        padding: 12px 14px;
        margin-bottom: 16px;
        background: var(--pl-bg);
      }
      .panel-head {
        display: flex;
        align-items: center;
        justify-content: space-between;
      }
      h2 {
        font-size: 0.98rem;
        margin: 0;
      }
      h3 {
        font-size: 0.8rem;
        color: var(--pl-fg-muted);
        font-weight: 600;
        margin: 12px 0 4px;
      }
      .panel-body {
        display: flex;
        gap: 20px;
        align-items: flex-start;
        margin-top: 8px;
      }
      .inputs {
        width: 320px;
        flex-shrink: 0;
      }
      .result {
        flex: 1;
        min-width: 0;
        font-size: 0.84rem;
      }
      .block {
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        padding: 10px 12px;
        margin: 0 0 12px;
        min-width: 0;
      }
      legend {
        font-size: 0.8rem;
        color: var(--pl-fg-muted);
        padding: 0 6px;
      }
      .check {
        display: flex;
        align-items: center;
        gap: 8px;
        font-size: 0.82rem;
        margin: 4px 0;
      }
      .mono {
        font-family: var(--pl-font-mono);
        font-size: 0.78rem;
      }
      code.mono {
        background: var(--pl-bg-muted);
        border-radius: 4px;
        padding: 0 4px;
      }
      .chips {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
      }
      .chip {
        display: inline-flex;
        align-items: center;
        gap: 4px;
        background: var(--pl-bg-muted);
        border: 1px solid var(--pl-border);
        border-radius: 12px;
        padding: 2px 8px;
      }
      .chip button {
        background: none;
        border: none;
        cursor: pointer;
        color: var(--pl-fg-muted);
        padding: 0 2px;
        border-radius: 4px;
      }
      .chip button:focus-visible {
        outline-offset: 0;
      }
      input[type='text'] {
        flex: 1;
        width: auto;
        min-width: 120px;
      }
      .facts {
        display: grid;
        grid-template-columns: max-content 1fr;
        gap: 4px 12px;
        margin: 0;
      }
      .facts dt {
        color: var(--pl-fg-muted);
      }
      .facts dd {
        margin: 0;
      }
      .rows {
        list-style: none;
        margin: 0;
        padding: 0;
      }
      .rows li {
        display: flex;
        flex-wrap: wrap;
        gap: 4px 10px;
        padding: 3px 0;
        border-bottom: 1px solid var(--pl-border);
      }
      .rows .via {
        color: var(--pl-fg-muted);
        font-size: 0.78rem;
      }
      .rows li.off,
      .off {
        color: var(--pl-fg-muted);
      }
      .bad {
        color: var(--pl-danger);
      }
      .hint {
        font-size: 0.76rem;
        color: var(--pl-fg-muted);
        margin: 4px 0;
      }
      .hint.bad {
        color: var(--pl-danger);
      }
      .muted {
        color: var(--pl-fg-muted);
        font-size: 0.84rem;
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
      .banner {
        padding: 8px 12px;
        border-radius: 6px;
        font-size: 0.82rem;
      }
      .banner-error {
        background: color-mix(in srgb, var(--pl-danger) 10%, transparent);
        color: var(--pl-danger);
      }
      /* Up to 800 px the inputs sit above the answer. */
      @media (max-width: 800px) {
        .panel-body {
          flex-direction: column;
          align-items: stretch;
        }
        .inputs {
          width: auto;
        }
      }
    `,
  ],
})
export class AccessPreviewComponent {
  private readonly svc = inject(AdminAccessService);
  private readonly agents = inject(AGENT_REGISTRY);
  private readonly tr = injectTranslate();
  private readonly branding = inject(BrandingService);

  /** Every role; the picker offers the custom ones (system roles go via the two memberships). */
  readonly roles = input.required<readonly AccessRole[]>();
  readonly status = input<AccessStatusResponse | null>(null);
  /** A request to show at once, e.g. from "View effect" on a role. A new object runs again. */
  readonly preset = input<AccessPreviewRequest | null>(null);
  readonly close = output<void>();

  protected readonly customRoles = computed(() => this.roles().filter((r) => r.kind === 'custom'));
  protected readonly requiredGroupName = computed(
    () => this.status()?.requiredGroup ?? this.tr('admin.preview.baseGroupFallback'),
  );
  protected readonly adminGroupName = computed(
    () => this.status()?.adminGroup ?? this.tr('admin.preview.adminGroupFallback'),
  );

  // ---- form ----------------------------------------------------------- #
  protected readonly model = linkedSignal<PreviewModel>(() => toModel(this.preset()));
  protected readonly previewForm = form(this.model);

  /** The request last asked for; a preset counts as asked. */
  private readonly submitted = linkedSignal<AccessPreviewRequest | undefined>(
    () => this.preset() ?? undefined,
  );

  private readonly previewRes = resource({
    params: () => this.submitted(),
    loader: ({ params }) => this.svc.preview(params),
  });
  protected readonly loading = this.previewRes.isLoading;
  protected readonly failure = computed(() => loadFailure(this.previewRes));
  protected readonly result = computed<AccessPreviewResponse | null>(() =>
    this.previewRes.hasValue() ? (this.previewRes.value() ?? null) : null,
  );

  // ---- answer --------------------------------------------------------- #
  protected readonly admissionText = computed(() => {
    const r = this.result();
    if (!r) return '';
    if (!r.admitted)
      return this.tr('admin.preview.admission.no', { product: this.branding.name() });
    switch (r.admittedVia) {
      case 'admin_group':
        return this.tr('admin.preview.admission.adminGroup', { group: this.adminGroupName() });
      case 'required_group':
        return this.tr('admin.preview.admission.requiredGroup', {
          group: this.requiredGroupName(),
        });
      case 'role':
        return this.tr('admin.preview.admission.role');
      default:
        return this.tr('admin.preview.admission.yes');
    }
  });

  protected readonly basisLabel = computed(() => {
    const r = this.result();
    return r ? this.tr(`admin.basis.${r.access.basis}`) : '';
  });

  protected readonly roleNames = computed(() => this.names(this.result()?.access.roles ?? []));

  protected readonly sourceRows = computed<ResultRow[]>(() => {
    const r = this.result();
    if (!r) return [];
    return r.access.sources.map((source) => {
      const grantedBy = r.provenance.sources.find((p) => p.source === source)?.grantedBy ?? [];
      return {
        key: source,
        label: sourceLabel(this.tr, source, this.agents()),
        state: '',
        via: this.via(grantedBy),
        off: false,
      };
    });
  });

  protected readonly featureRows = computed<ResultRow[]>(() => {
    const r = this.result();
    if (!r) return [];
    return ACCESS_FEATURES.map((feature) => {
      const grantedBy = r.provenance.features.find((p) => p.feature === feature)?.grantedBy ?? [];
      const unavailable = r.access.unavailable.find((u) => u.feature === feature);
      const on = r.access.features[feature];
      const state = on
        ? this.tr('common.yes')
        : unavailable
          ? this.tr('admin.preview.state.unavailable', {
              reason: this.tr(`admin.preview.reason.${unavailable.reason}`),
            })
          : this.tr('common.no');
      return {
        key: feature,
        label: featureLabel(this.tr, feature),
        state,
        via: this.via(grantedBy),
        off: !on,
      };
    });
  });

  protected readonly ignoredRows = computed<ResultRow[]>(() => {
    const r = this.result();
    if (!r) return [];
    return r.provenance.ignored.map((g) => ({
      key: `s:${g.source}`,
      label: sourceLabel(this.tr, g.source, this.agents()),
      state: this.tr('admin.preview.state.notConfigured'),
      via: this.via(g.grantedBy),
      off: true,
    }));
  });

  // ---- labels --------------------------------------------------------- #
  /** Role names as shown: system roles by their kind, custom roles by their label. */
  private names(refs: readonly AccessRoleRef[]): string {
    const roles = this.roles();
    return refs
      .map((ref) => {
        const role = roles.find((r) => r.id === ref.id);
        return role ? roleName(this.tr, role) : ref.label;
      })
      .join(', ');
  }

  /** "via HSE manager, Quality", or '' when no role is named. */
  private via(refs: readonly AccessRoleRef[]): string {
    return refs.length > 0 ? this.tr('admin.preview.via', { roles: this.names(refs) }) : '';
  }

  // ---- actions -------------------------------------------------------- #
  protected toggleRole(id: string): void {
    this.previewForm
      .roleIds()
      .value.update((ids) => (ids.includes(id) ? ids.filter((i) => i !== id) : [...ids, id]));
  }

  protected addTyped(input: HTMLInputElement): void {
    this.addGroups(input.value);
    input.value = '';
  }

  protected removeGroup(group: string): void {
    this.previewForm.groups().value.update((groups) => groups.filter((g) => g !== group));
  }

  /** Runs the preview; a group name typed but not yet added counts too. */
  protected run(input: HTMLInputElement): void {
    this.addTyped(input);
    const m = this.model();
    this.submitted.set({
      roleIds: [...m.roleIds],
      groups: [...m.groups],
      inRequiredGroup: m.inRequiredGroup,
      inAdminGroup: m.inAdminGroup,
    });
  }

  /** Adds each comma-separated name once (compared case-insensitively). */
  private addGroups(raw: string): void {
    const typed = raw
      .split(',')
      .map((g) => g.trim())
      .filter(Boolean);
    if (typed.length === 0) return;
    this.previewForm.groups().value.update((groups) => {
      const next = [...groups];
      for (const g of typed) {
        if (!next.some((n) => n.toLowerCase() === g.toLowerCase())) next.push(g);
      }
      return next;
    });
  }
}
