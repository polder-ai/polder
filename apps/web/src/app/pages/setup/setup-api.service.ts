/**
 * Web client for the setup wizard's gateway routes (`/api/setup/*`, issue #48), behind the
 * gateway's admin check (the `polder_admin` cookie of single-user mode) and its Host/Origin
 * check. The wizard page is a convenience; the gateway is the boundary.
 *
 * A failure becomes a SetupApiError with the text to show (`setup.errors.<code>` for the setup
 * API's own codes, else the usual HTTP texts), the server's English `message` (shown as plain
 * text next to it, never as HTML), and for a 404 without a setup code `signIn`: the routes
 * exist in single-user mode only, so sign-in is on.
 *
 * A model download always sends `acceptLicenses: []` and `confirmNetwork: true`: the page
 * calls it only after the admin confirmed the network use (ADR 0008). No model of the current
 * profiles carries a license that needs accepting.
 */

import { Service } from '@angular/core';
import {
  SETUP_ERROR_CODES,
  type SetupErrorCode,
  type SetupFinishResponse,
  type SetupIndexRequest,
  type SetupIndexResponse,
  type SetupJob,
  type SetupJobRef,
  type SetupLibreOfficeRequest,
  type SetupModelsDownloadRequest,
  type SetupOcrRequest,
  type SetupStatus,
} from '@polder-ai/shared-types';

import { environment } from '../../../environments/environment';
import { injectApiFetch } from '../../http/api-transport';
import { httpErrorText } from '../../i18n/error-texts';
import { type I18nText, i18nText } from '../../i18n/i18n-text';

/** Longest server text the wizard shows; run-all's own texts are far shorter. */
const MAX_SERVER_TEXT = 500;

/** The reason of a refusal as a code for the page language (`reasonCode`, `reasonParams`). */
export interface SetupRefusalReason {
  code: string;
  params: Readonly<Record<string, unknown>>;
}

export class SetupApiError extends Error {
  constructor(
    readonly status: number,
    /** What to show, as a translation key. */
    readonly text: I18nText,
    readonly code: SetupErrorCode | null = null,
    /** The server's English reason, as plain text; null when it gave none. */
    readonly serverMessage: string | null = null,
    /** Per rejected field, the API's English reason. */
    readonly fieldErrors: Readonly<Record<string, string>> = {},
    /** Why run-all refused the request, as a code with its values (#261); null without one. */
    readonly reason: SetupRefusalReason | null = null,
  ) {
    super(text.key);
    this.name = 'SetupApiError';
  }

  /** The setup routes do not exist here: sign-in is on (they answer 404 then). */
  get signIn(): boolean {
    return this.status === 404 && this.code === null;
  }
}

/** Answer of POST /api/setup/index with its status: 202 started, 200 already running. */
export interface SetupIndexAnswer extends SetupIndexResponse {
  status: number;
}

@Service()
export class SetupApiService {
  private readonly apiFetch = injectApiFetch();
  private readonly base = `${environment.apiBaseUrl}/api/setup`;

  status(signal?: AbortSignal): Promise<SetupStatus> {
    return this.json<SetupStatus>('GET', '/status', undefined, signal);
  }

  /** Starts the hardware detection, or answers the one that runs or succeeded. */
  hardware(signal?: AbortSignal): Promise<SetupJob> {
    return this.json<SetupJob>('POST', '/hardware', undefined, signal);
  }

  /** Downloads the models of `profileId`. Call only after the admin confirmed the network use. */
  download(profileId: string, signal?: AbortSignal): Promise<SetupJobRef> {
    const body: SetupModelsDownloadRequest = {
      profileId,
      acceptLicenses: [],
      confirmNetwork: true,
    };
    return this.json<SetupJobRef>('POST', '/models/download', body, signal);
  }

  importPack(profileId: string, path: string, signal?: AbortSignal): Promise<SetupJobRef> {
    return this.json<SetupJobRef>('POST', '/models/import', { profileId, path }, signal);
  }

  /**
   * Starts the search for model packs on this computer, or answers the one that runs. An
   * older run-all does not know it: a SetupApiError with code `invalid`.
   */
  findPacks(signal?: AbortSignal): Promise<SetupJob> {
    return this.json<SetupJob>('POST', '/models/find-packs', undefined, signal);
  }

  folder(path: string, signal?: AbortSignal): Promise<SetupJobRef> {
    return this.json<SetupJobRef>('POST', '/folder', { path }, signal);
  }

  /**
   * Starts the search for an installed LibreOffice and the stored choice (read-only), or answers
   * the one that runs. An older run-all does not know it: a SetupApiError with code `invalid`.
   */
  findLibreOffice(signal?: AbortSignal): Promise<SetupJob> {
    return this.json<SetupJob>('POST', '/libreoffice/find', undefined, signal);
  }

  /**
   * Switches the installed LibreOffice for `.doc` and `.xls` on (with the path of its program,
   * which the job validates) or off (ADR 0021).
   */
  libreOffice(request: SetupLibreOfficeRequest, signal?: AbortSignal): Promise<SetupJobRef> {
    return this.json<SetupJobRef>('POST', '/libreoffice', request, signal);
  }

  /** Switches reading scanned documents (OCR) on or off; the job restarts the documents agent. */
  ocr(request: SetupOcrRequest, signal?: AbortSignal): Promise<SetupJobRef> {
    return this.json<SetupJobRef>('POST', '/ocr', request, signal);
  }

  /** Adds Polder to the Windows Start menu (#234); run-all offers it for a Windows bundle only. */
  startMenuShortcut(signal?: AbortSignal): Promise<SetupJobRef> {
    return this.json<SetupJobRef>('POST', '/start-menu-shortcut', undefined, signal);
  }

  /**
   * "Test this computer" (#313): run-all measures the recorded profile's model, already on disk,
   * and recommends a profile. Optional: setup never needs it. Takes no body.
   */
  benchmark(signal?: AbortSignal): Promise<SetupJobRef> {
    return this.json<SetupJobRef>('POST', '/benchmark', undefined, signal);
  }

  job(id: string, signal?: AbortSignal): Promise<SetupJob> {
    return this.json<SetupJob>('GET', `/jobs/${encodeURIComponent(id)}`, undefined, signal);
  }

  cancel(id: string, signal?: AbortSignal): Promise<SetupJob> {
    return this.json<SetupJob>('POST', `/jobs/${encodeURIComponent(id)}/cancel`, undefined, signal);
  }

  finish(signal?: AbortSignal): Promise<SetupFinishResponse> {
    return this.json<SetupFinishResponse>('POST', '/finish', undefined, signal);
  }

  /**
   * Starts indexing. With `retryFailed` the run also parses the files that failed before
   * (issue #402); the answer's `filesToRetry` says how many, when known. A plain run sends no
   * body, as before.
   */
  async index(signal?: AbortSignal, options: SetupIndexRequest = {}): Promise<SetupIndexAnswer> {
    const body = options.retryFailed === true ? { retryFailed: true } : undefined;
    const res = await this.send('POST', '/index', body, signal);
    const answer = (await res.json()) as SetupIndexResponse;
    return { ...answer, status: res.status };
  }

  private async json<T>(
    method: string,
    path: string,
    body: unknown,
    signal: AbortSignal | undefined,
  ): Promise<T> {
    const res = await this.send(method, path, body, signal);
    return (await res.json()) as T;
  }

  private async send(
    method: string,
    path: string,
    body: unknown,
    signal: AbortSignal | undefined,
  ): Promise<Response> {
    const headers: Record<string, string> = { Accept: 'application/json' };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    let res: Response;
    try {
      res = await this.apiFetch(`${this.base}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        cache: 'no-store',
        signal,
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') throw err;
      throw new SetupApiError(0, i18nText('errors.network'));
    }
    if (!res.ok) throw await toError(res);
    return res;
  }
}

/** A server text as plain, printable text of bounded length, or null. */
export function serverText(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const text = value.replace(/[\u0000-\u001f\u007f]+/g, ' ').trim();
  return text ? text.slice(0, MAX_SERVER_TEXT) : null;
}

async function toError(res: Response): Promise<SetupApiError> {
  let parsed: unknown = null;
  try {
    parsed = await res.json();
  } catch {
    // Not JSON: a proxy or error page; the status decides.
  }
  const body =
    parsed !== null && typeof parsed === 'object' ? (parsed as Record<string, unknown>) : {};
  const code = SETUP_ERROR_CODES.find((c) => c === body['code']) ?? null;
  if (code === null) {
    return new SetupApiError(res.status, httpErrorText(res.status, parsed));
  }
  const fields = body['fieldErrors'];
  const fieldErrors =
    fields !== null && typeof fields === 'object'
      ? Object.fromEntries(
          Object.entries(fields as Record<string, unknown>).flatMap(([key, value]) => {
            const text = serverText(value);
            return text === null ? [] : [[key, text] as [string, string]];
          }),
        )
      : {};
  const reasonCode = body['reasonCode'];
  const reasonParams = body['reasonParams'];
  const reason: SetupRefusalReason | null =
    typeof reasonCode === 'string' && reasonCode !== ''
      ? {
          code: reasonCode,
          params:
            reasonParams !== null && typeof reasonParams === 'object'
              ? (reasonParams as Record<string, unknown>)
              : {},
        }
      : null;
  return new SetupApiError(
    res.status,
    i18nText(`setup.errors.${code}`),
    code,
    serverText(body['message']),
    fieldErrors,
    reason,
  );
}
