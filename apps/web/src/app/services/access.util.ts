/**
 * The signed-in user's effective access (roles and permissions), for every
 * part of the web app that hides or greys out what a role does not allow.
 *
 * Kept apart from {@link CapabilitiesService} (like CURRENT_USER_ID in
 * `identity.service.ts` and GATEWAY_RECONNECTS in `gateway-reconnect.util.ts`):
 * this module imports nothing of the app, so the API transport, the thumbnail
 * components and the pollers can read the access, or report a policy 403,
 * without depending on the capabilities load and its HTTP client.
 *
 *   - {@link CURRENT_ACCESS} holds `capabilities.access`; only
 *     CapabilitiesService writes it.
 *   - {@link ACCESS_DENIALS} counts the policy 403s the app ran into;
 *     CapabilitiesService follows it and loads the capabilities again.
 *   - The pure helpers turn an access into gates and texts (translation
 *     keys, see i18n/i18n-text.ts). Without an access (access control off)
 *     every gate is open: the UI behaves as it did before roles existed.
 */

import {
  InjectionToken,
  type WritableSignal,
  effect,
  inject,
  signal,
  untracked,
} from '@angular/core';
import {
  ACCESS_DENIED_CODES,
  type AccessDeniedBody,
  type AccessFeature,
  type EffectiveAccess,
  type RetrievalSource,
} from '@polder-ai/shared-types';

import { type I18nText, i18nText } from '../i18n/i18n-text';

/**
 * The user's effective access:
 *   - `undefined` while the capabilities have not settled yet;
 *   - `null` when the gateway sends none: access control is off (or the
 *     capabilities could not be loaded), so nothing is gated;
 *   - otherwise what the server enforces for this user.
 */
export type CurrentAccess = EffectiveAccess | null | undefined;

export const CURRENT_ACCESS = new InjectionToken<WritableSignal<CurrentAccess>>('CURRENT_ACCESS', {
  providedIn: 'root',
  factory: () => signal<CurrentAccess>(undefined),
});

/** The latest policy 403, numbered so the same body twice still counts twice. */
export interface AccessDenial {
  seq: number;
  body: AccessDeniedBody;
}

export const ACCESS_DENIALS = new InjectionToken<WritableSignal<AccessDenial | null>>(
  'ACCESS_DENIALS',
  { providedIn: 'root', factory: () => signal<AccessDenial | null>(null) },
);

/**
 * Returns a function that records a policy 403, so the capabilities load
 * again and the UI adapts. Call it in an injection context, e.g. a field
 * initializer; the returned function can be called anywhere.
 */
export function injectReportAccessDenied(): (body: AccessDeniedBody) => void {
  const denials = inject(ACCESS_DENIALS);
  return (body) => denials.update((last) => ({ seq: (last?.seq ?? 0) + 1, body }));
}

/**
 * Runs `handler` once for each policy 403 reported after this call. Call it
 * from an injection context, e.g. a service constructor; `handler` runs
 * untracked.
 */
export function onAccessDenied(handler: (body: AccessDeniedBody) => void): void {
  const denials = inject(ACCESS_DENIALS);
  let seen = untracked(denials)?.seq ?? 0;
  effect(() => {
    const denial = denials();
    if (denial && denial.seq !== seen) {
      seen = denial.seq;
      untracked(() => handler(denial.body));
    }
  });
}

/** A policy 403, thrown by ApiService for the routes it guards. */
export class AccessDeniedError extends Error {
  readonly status = 403;

  constructor(readonly body: AccessDeniedBody) {
    super(body.message || `access denied: ${body.code}`);
    this.name = 'AccessDeniedError';
  }
}

const DENIED_CODES: readonly string[] = ACCESS_DENIED_CODES;

/**
 * The body as an AccessDeniedBody when it is one — a JSON object whose
 * `code` is a known policy code — else null: a 403 of another kind (e.g. the
 * admin RoleGuard) is not a policy decision.
 */
export function accessDeniedBody(value: unknown): AccessDeniedBody | null {
  if (value === null || typeof value !== 'object') {
    return null;
  }
  const code = (value as { code?: unknown }).code;
  if (typeof code !== 'string' || !DENIED_CODES.includes(code)) {
    return null;
  }
  const message = (value as { message?: unknown }).message;
  return {
    ...(value as AccessDeniedBody),
    statusCode: 403,
    message: typeof message === 'string' ? message : '',
  };
}

/* ------------------------------------------------------------------ gates */

/**
 * How the UI treats a feature:
 *   - `granted`: usable;
 *   - `unavailable`: a role grants it, but it cannot be used right now (no
 *     configured source, no chat) — greyed out with an explanation;
 *   - `hidden`: no role grants it — not shown at all.
 */
export type FeatureGate = 'granted' | 'unavailable' | 'hidden';

export function featureGate(access: CurrentAccess, feature: AccessFeature): FeatureGate {
  if (!access) {
    return 'granted';
  }
  if (access.features[feature]) {
    return 'granted';
  }
  return access.unavailable.some((u) => u.feature === feature) ? 'unavailable' : 'hidden';
}

/**
 * Whether the user may use `source`; always true without access control.
 * A `project`, `incognito` or `conversation` snippet is the user's own
 * document: no role grants it, and its media is never granted (their images
 * are not served).
 */
export function sourceGranted(access: CurrentAccess, source: RetrievalSource): boolean {
  if (source === 'project' || source === 'incognito' || source === 'conversation') {
    return false;
  }
  return !access || access.sources.includes(source);
}

/**
 * Whether document analysis is offered (attach button, drop-zone, tool
 * picker). A document is analysed from the composer, so it also needs
 * local chat: the server switches `documents` off without it (`unavailable`
 * reason `no_chat`), and this gate never offers an attach button on a
 * disabled composer either way. Always true without roles.
 */
export function documentsOffered(access: CurrentAccess): boolean {
  return (
    featureGate(access, 'documents') === 'granted' && featureGate(access, 'localChat') === 'granted'
  );
}

/* ------------------------------------------------------------------ texts */

/** Translation key of a source's display name. */
export function sourceNameKey(source: RetrievalSource): string {
  return `common.sources.${source}`;
}

/** Translation key of a feature's display name. */
export function featureNameKey(feature: AccessFeature): string {
  return `common.features.${feature}`;
}

/** The inline text for a policy 403, per code; it names only what was asked for. */
export function accessDeniedText(body: AccessDeniedBody): I18nText {
  switch (body.code) {
    case 'no_access_role':
      return i18nText('errors.access.no_access_role');
    case 'feature_not_granted':
      return body.feature
        ? i18nText('errors.access.feature_not_granted', {
            feature: i18nText(featureNameKey(body.feature)),
          })
        : i18nText('errors.access.feature_not_granted_any');
    case 'source_not_granted':
      return body.source
        ? i18nText('errors.access.source_not_granted', {
            source: i18nText(sourceNameKey(body.source)),
          })
        : i18nText('errors.access.source_not_granted_any');
  }
}

/**
 * Why the composer is disabled, or null while the user can ask something:
 * local chat is not usable for this role.
 */
export function askBlockedText(access: CurrentAccess): I18nText | null {
  const chat = featureGate(access, 'localChat');
  if (chat === 'granted') {
    return null;
  }
  const key = chat === 'hidden' ? 'errors.access.ask_not_granted' : 'errors.access.ask_unavailable';
  // A role that grants documents but no chat: say why the attach button is missing too.
  return i18nText(featureGate(access, 'documents') !== 'hidden' ? `${key}_documents` : key);
}

/** A translate function, e.g. `TranslocoService.translate` bound to the service. */
export type TranslateFn = (key: string, params?: Record<string, unknown>) => string;

/**
 * "My access" in one line, e.g. "Access via: Finance · Sources: Files ·
 * Documents: yes". Own data only; null without access control.
 */
export function accessSummary(access: CurrentAccess, t: TranslateFn): string | null {
  if (!access) {
    return null;
  }
  const via = access.roles.length
    ? access.roles.map((r) => r.label).join(', ')
    : t(`shell.access.basis.${access.basis}`);
  const sources = access.sources.length
    ? access.sources.map((s) => t(sourceNameKey(s))).join(', ')
    : t('shell.access.none');
  const documents = t(access.features.documents ? 'common.yes' : 'common.no');
  return t('shell.access.summary', { via, sources, documents });
}
