/**
 * Web client for the runtime settings (ADR 0011): GET and PUT
 * `/api/settings`, behind the gateway's RoleGuard (admin group with sign-in,
 * the `polder_admin` cookie in single-user mode) and its Host/Origin check.
 * The admin pages are a convenience; the gateway is the boundary.
 *
 * A failure becomes an AppSettingsError carrying the text to show
 * (`errors.settings.<code>`, or the status text of `errors.*`) and, for a
 * 400 `invalid`, the API's reason per key (`fieldErrors`, English).
 */

import { Service } from '@angular/core';
import {
  type AppSettingsResponse,
  type AppSettingsUpdate,
  SETTINGS_ERROR_CODES,
  type SettingsErrorCode,
} from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { injectApiFetch } from '../http/api-transport';
import { httpErrorText } from '../i18n/error-texts';
import { type I18nText, i18nText } from '../i18n/i18n-text';

export class AppSettingsError extends Error {
  constructor(
    readonly status: number,
    /** What to show, as a translation key. */
    readonly text: I18nText,
    readonly code: SettingsErrorCode | null = null,
    /** Per rejected key, the API's English reason. */
    readonly fieldErrors: Readonly<Record<string, string>> = {},
  ) {
    super(text.key);
    this.name = 'AppSettingsError';
  }
}

@Service()
export class AppSettingsService {
  private readonly apiFetch = injectApiFetch();
  private readonly url = `${environment.apiBaseUrl}/api/settings`;
  private readonly logoutUrl = `${environment.apiBaseUrl}/admin/logout`;

  get(): Promise<AppSettingsResponse> {
    return this.request('GET');
  }

  /** A partial update: a string sets a key, null resets it to polder.yaml. */
  update(body: AppSettingsUpdate): Promise<AppSettingsResponse> {
    return this.request('PUT', body);
  }

  /**
   * Single-user mode: ends every admin session on the gateway and clears this browser's admin
   * cookie (POST /admin/logout, 204).
   */
  async signOut(): Promise<void> {
    let res: Response;
    try {
      res = await this.apiFetch(this.logoutUrl, { method: 'POST' });
    } catch {
      throw new AppSettingsError(0, i18nText('errors.network'));
    }
    if (!res.ok) throw await toError(res);
  }

  private async request(method: string, body?: unknown): Promise<AppSettingsResponse> {
    const headers: Record<string, string> = { Accept: 'application/json' };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    let res: Response;
    try {
      res = await this.apiFetch(this.url, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch {
      throw new AppSettingsError(0, i18nText('errors.network'));
    }
    if (!res.ok) throw await toError(res);
    return (await res.json()) as AppSettingsResponse;
  }
}

async function toError(res: Response): Promise<AppSettingsError> {
  let parsed: unknown = null;
  try {
    parsed = await res.json();
  } catch {
    // Not JSON: a proxy or error page; the status decides.
  }
  const body =
    parsed !== null && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
  const code = SETTINGS_ERROR_CODES.find((c) => c === body['code']) ?? null;
  if (code) {
    const fields = body['fieldErrors'];
    const fieldErrors =
      fields !== null && typeof fields === 'object'
        ? Object.fromEntries(
            Object.entries(fields as Record<string, unknown>).filter(
              (e): e is [string, string] => typeof e[1] === 'string',
            ),
          )
        : {};
    return new AppSettingsError(res.status, i18nText(`errors.settings.${code}`), code, fieldErrors);
  }
  return new AppSettingsError(res.status, httpErrorText(res.status, parsed));
}
