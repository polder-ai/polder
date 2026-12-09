/**
 * Web client for the runtime settings (ADR 0011): GET and PUT
 * `/api/settings`, behind the gateway's RoleGuard (admin group with sign-in,
 * the `polder_admin` cookie in single-user mode) and its Host/Origin check.
 * The admin pages are a convenience; the gateway is the boundary.
 *
 * A failure becomes an AppSettingsError carrying the text to show
 * (`errors.settings.<code>`, or the status text of `errors.*`) and, for a
 * 400 `invalid`, the API's reason per key (`fieldErrors`, English).
 * `settingFieldErrors` turns those reasons into texts in the page's language.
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

/** The gateway's reasons for a refused value, each with the translation that says the same. */
const FIELD_ERROR_RULES: readonly {
  pattern: RegExp;
  key: string;
  params?: (match: RegExpMatchArray) => Record<string, string>;
}[] = [
  {
    pattern: /^must be 1 to (\d+) characters/,
    key: 'errors.settings.field.length',
    params: (m) => ({ max: m[1] ?? '' }),
  },
  { pattern: /^must start with a letter or digit/, key: 'errors.settings.field.namePattern' },
  { pattern: /^must not contain control, invisible/, key: 'errors.settings.field.invisible' },
  // The translation names single braces: a pair of them in the text would read as a placeholder.
  { pattern: /^must not contain \{\{ or \}\}/, key: 'errors.settings.field.braces' },
  { pattern: /^must be a color/, key: 'errors.settings.field.color' },
  { pattern: /^fails the WCAG /, key: 'errors.settings.field.contrast' },
  {
    pattern: /^must be a whole number of megabytes from 1 to (\d+)/,
    key: 'errors.settings.field.fileSize',
    params: (m) => ({ max: m[1] ?? '' }),
  },
];

/** The text for one refused value: the gateway's English reason, translated; else a generic one. */
export function settingFieldError(reason: string): I18nText {
  for (const rule of FIELD_ERROR_RULES) {
    const match = rule.pattern.exec(reason);
    if (match) return i18nText(rule.key, rule.params?.(match));
  }
  return i18nText('errors.settings.field.invalid');
}

/** `settingFieldError` for every key of an AppSettingsError's `fieldErrors`. */
export function settingFieldErrors(
  fieldErrors: Readonly<Record<string, string>>,
): Readonly<Record<string, I18nText>> {
  return Object.fromEntries(Object.entries(fieldErrors).map(([k, v]) => [k, settingFieldError(v)]));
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
