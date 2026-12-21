/**
 * Errors of roles and permissions.
 *
 *   - AccessDeniedException: the policy 403 of an enforced route, with an
 *     AccessDeniedBody. The message names only what was asked for — never
 *     other roles or groups. Streaming routes must throw it before any SSE
 *     header, so the web app can read the JSON body.
 *   - AccessAdminException: the error of the admin API and of the policy
 *     mutations, with an AccessAdminErrorBody. The mutation primitives in
 *     AccessPolicyService throw it directly, so the admin controller only
 *     has to let it through.
 *
 * Every body carries a stable `code`: the web app shows its own text for it
 * and uses the English `message` only as a fallback.
 */

import { ForbiddenException, HttpException, HttpStatus } from '@nestjs/common';
import type {
  AccessAdminErrorBody,
  AccessAdminErrorCode,
  AccessDeniedBody,
  AccessFeature,
  AccessUnavailableReason,
  AgentSource,
} from '@polder-ai/shared-types';

/**
 * User-facing names of the built-in agents, as in the web app's source list. Any other agent is
 * named by its manifest's display name.
 */
const BUILTIN_SOURCE_LABELS: Readonly<Record<string, string>> = {
  confluence: 'Confluence',
  jira: 'Jira',
  filesystem: 'Files',
};

/** A source's English name: the built-in label, else `displayName`, else the id. */
export function sourceLabel(source: AgentSource, displayName?: string): string {
  return Object.hasOwn(BUILTIN_SOURCE_LABELS, source)
    ? (BUILTIN_SOURCE_LABELS[source] ?? source)
    : (displayName ?? source);
}

const FEATURE_DENIED: Readonly<Record<AccessFeature, string>> = {
  localChat: 'Your role does not grant access to local questions.',
  documents: 'Your role does not grant access to document analysis.',
};

const FEATURE_UNAVAILABLE: Readonly<Record<AccessUnavailableReason, string>> = {
  no_sources:
    'Local questions are not available to you right now: your role grants no source that is active on this server.',
  no_chat:
    'Document analysis is not available to you right now: it also requires access to local questions.',
};

export class AccessDeniedException extends ForbiddenException {
  constructor(readonly body: AccessDeniedBody) {
    super(body);
  }

  get code(): AccessDeniedBody['code'] {
    return this.body.code;
  }

  static noAccessRole(): AccessDeniedException {
    return new AccessDeniedException({
      statusCode: 403,
      code: 'no_access_role',
      message:
        'You no longer have access to Polder. Sign in again or ask your administrator for access.',
    });
  }

  /** `unavailable`: the feature is granted but switched off (AccessUnavailableFeature) — same code, other text. */
  static feature(
    feature: AccessFeature,
    unavailable?: AccessUnavailableReason,
  ): AccessDeniedException {
    return new AccessDeniedException({
      statusCode: 403,
      code: 'feature_not_granted',
      message: unavailable ? FEATURE_UNAVAILABLE[unavailable] : FEATURE_DENIED[feature],
      feature,
    });
  }

  /** `displayName`: the agent's manifest name, used when `source` is not a built-in agent. */
  static source(source: AgentSource, displayName?: string): AccessDeniedException {
    const label = sourceLabel(source, displayName);
    return new AccessDeniedException({
      statusCode: 403,
      code: 'source_not_granted',
      message: `Your role does not grant access to the source ${label}.`,
      source,
    });
  }
}

const ADMIN_STATUS: Readonly<Record<AccessAdminErrorCode, number>> = {
  invalid: HttpStatus.BAD_REQUEST,
  immutable: HttpStatus.BAD_REQUEST,
  duplicate: HttpStatus.CONFLICT,
  version_conflict: HttpStatus.CONFLICT,
  not_found: HttpStatus.NOT_FOUND,
  system_role: HttpStatus.BAD_REQUEST,
  too_many_roles: HttpStatus.BAD_REQUEST,
  too_large: HttpStatus.PAYLOAD_TOO_LARGE,
};

export class AccessAdminException extends HttpException {
  readonly body: AccessAdminErrorBody;

  constructor(code: AccessAdminErrorCode, message: string, field?: string) {
    const body: AccessAdminErrorBody = {
      statusCode: ADMIN_STATUS[code],
      code,
      message,
      ...(field !== undefined ? { field } : {}),
    };
    super(body, body.statusCode);
    this.body = body;
  }

  get code(): AccessAdminErrorCode {
    return this.body.code;
  }

  get field(): string | undefined {
    return this.body.field;
  }

  static invalid(field: string, message: string): AccessAdminException {
    return new AccessAdminException('invalid', message, field);
  }

  static immutable(field: string, message: string): AccessAdminException {
    return new AccessAdminException('immutable', message, field);
  }

  static duplicate(field: string, message: string): AccessAdminException {
    return new AccessAdminException('duplicate', message, field);
  }

  static versionConflict(): AccessAdminException {
    return new AccessAdminException(
      'version_conflict',
      'Someone else changed this role in the meantime. Reload the role.',
      'version',
    );
  }

  static notFound(message: string): AccessAdminException {
    return new AccessAdminException('not_found', message);
  }

  static systemRole(): AccessAdminException {
    return new AccessAdminException(
      'system_role',
      'The system roles Administrator and Standard cannot be deleted.',
    );
  }

  static tooManyRoles(max: number): AccessAdminException {
    return new AccessAdminException(
      'too_many_roles',
      `At most ${max} roles can exist besides Administrator and Standard.`,
    );
  }

  static tooLarge(maxBytes: number): AccessAdminException {
    return new AccessAdminException(
      'too_large',
      `The import file is larger than ${Math.round(maxBytes / 1024)} KB.`,
    );
  }
}
