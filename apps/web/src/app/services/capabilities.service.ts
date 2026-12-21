/**
 * What the gateway offers this user (`GET /api/config/capabilities`): with
 * roles and permissions on, the effective access (`access`).
 *
 * Loaded with a resource as soon as the service is first injected. A failed
 * first call counts as "no access control" (nothing gated, the server still
 * enforces); a failed later call keeps what the last one said. The
 * capabilities load again:
 *   - when the gateway comes back after an outage the connectivity poll saw,
 *     if the last load failed or carried an access (the API may have
 *     restarted with other roles);
 *   - when the tab becomes visible again and the last load carried an access
 *     and is more than a minute old;
 *   - after every policy 403 anywhere in the app (ACCESS_DENIALS), so the UI
 *     follows a role change at once.
 *
 * The access itself is published through CURRENT_ACCESS (`access.util.ts`),
 * for the parts of the app that must not depend on this load; the
 * assistant's name (`assistantName`) likewise through ASSISTANT_NAME
 * (`assistant.util.ts`), and the enabled agents (`agents`) through
 * AGENT_REGISTRY (`access.util.ts`). A failed load keeps the last name and
 * agents.
 */

import { DOCUMENT, DestroyRef, Service, computed, inject, signal, untracked } from '@angular/core';
import { HttpErrorResponse } from '@angular/common/http';
import { rxResource } from '@angular/core/rxjs-interop';
import type { CapabilitiesResponse, EffectiveAccess } from '@polder-ai/shared-types';
import { catchError, of, tap } from 'rxjs';

import {
  AGENT_REGISTRY,
  CURRENT_ACCESS,
  accessDeniedBody,
  agentsOf,
  onAccessDenied,
} from './access.util';
import { ApiService } from './api.service';
import { ASSISTANT_NAME, assistantNameOf } from './assistant.util';
import { onGatewayReconnect } from './gateway-reconnect.util';

const DEFAULT_CAPABILITIES: CapabilitiesResponse = {};

/** A load older than this is refreshed when the tab becomes visible again. */
export const CAPABILITIES_STALE_MS = 60_000;

@Service()
export class CapabilitiesService {
  private readonly api = inject(ApiService);
  private readonly doc = inject(DOCUMENT);
  private readonly currentAccess = inject(CURRENT_ACCESS);
  private readonly assistantName = inject(ASSISTANT_NAME);
  private readonly agentRegistry = inject(AGENT_REGISTRY);
  /** True when the last load failed; a gateway comeback loads them again. */
  private failed = false;
  /** The last capabilities the gateway answered; a failed reload keeps them. */
  private lastGood: CapabilitiesResponse | null = null;
  /** When the last load settled (epoch ms), for the visibility refresh. */
  private settledAt: number | null = null;
  /** A policy 403 said `no_access_role`; cleared by the next successful load. */
  private readonly _noAccess = signal<boolean>(false);

  private readonly loaded = rxResource({
    stream: () =>
      this.api.getCapabilities().pipe(
        tap((caps) => {
          this.failed = false;
          this.lastGood = caps;
          this._noAccess.set(false);
          this.assistantName.set(assistantNameOf(caps));
          this.agentRegistry.set(agentsOf(caps));
          this.settle(caps.access ?? null);
        }),
        catchError((err: unknown) => {
          if (accessDeniedBody(errorBody(err))?.code === 'no_access_role') {
            // The gateway refuses even the capabilities: blocked, not broken.
            this._noAccess.set(true);
          } else {
            this.failed = true;
            console.warn('[capabilities] call failed, nothing gated until it loads:', err);
          }
          const kept = this.lastGood ?? DEFAULT_CAPABILITIES;
          this.settle(kept.access ?? null);
          return of(kept);
        }),
      ),
    defaultValue: DEFAULT_CAPABILITIES,
  });

  constructor() {
    // Started while the gateway was down: once it is back, load again. With
    // roles on, a comeback may be a restart with other roles: load again as
    // well.
    onGatewayReconnect(() => {
      if (this.failed || this.enforced()) {
        this.loaded.reload();
      }
    });
    // A policy 403 means the access the UI shows is out of date.
    onAccessDenied((body) => {
      if (body.code === 'no_access_role') {
        this._noAccess.set(true);
      }
      this.reload();
    });
    const onVisibility = (): void => this.onVisibilityChange();
    this.doc.addEventListener('visibilitychange', onVisibility);
    inject(DestroyRef).onDestroy(() =>
      this.doc.removeEventListener('visibilitychange', onVisibility),
    );
  }

  /** The gateway's capabilities; empty until (or unless) the call succeeds. */
  readonly capabilities = computed<CapabilitiesResponse>(() =>
    this.loaded.hasValue() ? this.loaded.value() : DEFAULT_CAPABILITIES,
  );

  /**
   * This user's effective access: `undefined` until the first load settles,
   * `null` while access control is off. See CURRENT_ACCESS.
   */
  readonly access = this.currentAccess.asReadonly();

  /**
   * True when the user has no access to Polder at all (any more): the
   * capabilities say `basis: 'none'`, or a policy 403 said `no_access_role`.
   * The chat page then shows a blocking notice.
   */
  readonly blocked = computed<boolean>(
    () => this._noAccess() || this.currentAccess()?.basis === 'none',
  );

  /** Loads the capabilities again now (e.g. after a policy 403). */
  reload(): void {
    this.loaded.reload();
  }

  /** Records a settled load: publishes its access and notes the time. */
  private settle(access: EffectiveAccess | null): void {
    this.settledAt = Date.now();
    this.currentAccess.set(access);
  }

  /** True while roles are enforced for this user, or the gateway refused them. */
  private enforced(): boolean {
    return untracked(this.currentAccess) != null || untracked(this._noAccess);
  }

  private onVisibilityChange(): void {
    if (this.doc.hidden || !this.enforced() || this.settledAt === null) {
      return;
    }
    if (Date.now() - this.settledAt > CAPABILITIES_STALE_MS) {
      this.reload();
    }
  }
}

/** The JSON body of a failed HttpClient call, if any. */
function errorBody(err: unknown): unknown {
  return err instanceof HttpErrorResponse ? err.error : null;
}
