/**
 * AuthService — front-end side of the OIDC sign-in (backend for frontend).
 *
 * The API owns the OIDC dance and only exposes a session cookie and
 * `/api/auth/me` to the web app. We expose:
 *
 *   - `user` signal — current SessionUser or null
 *   - `loading` signal — true while a /me probe is in flight and the login
 *                         state is still unknown (no usable answer yet)
 *   - `initialized` signal — flips to true once the first /me probe has
 *                         settled (any outcome) and never flips back;
 *                         the start-up splash waits for it
 *   - `login()`        — navigate the browser to /api/auth/login; the BE
 *                         responds with a 302 to Keycloak which leads to
 *                         the callback and finally back to the FE
 *   - `logout()`       — POST /api/auth/logout, then redirect to the
 *                         Keycloak end-session URL the BE returned
 *   - `refresh()`      — re-run the /me probe (e.g. after callback returns);
 *                         `refresh({ maxAgeMs })` reuses a recent answer
 *                         instead (the admin guard)
 *   - `loginView` signal — what the login overlay shows (see login-flow.ts)
 *
 * Automatic login: on the first usable answer of a page load that says
 * "sign-in on, no session", `decideLoginView()` decides between sending the
 * browser to /api/auth/login right away (single sign-on signs users in
 * without a prompt) and a manual overlay (loop guard, just logged out, a
 * callback error from `?auth_error=`, a 403 `group_required`, autoLogin
 * switched off in polder.yaml). A session that ends later in the page load
 * only brings up the overlay; it never redirects. The `?auth_error=`
 * parameter is taken off the URL when the service starts. The 401/403
 * `code` (AuthErrorCode in shared-types) picks the overlay's text.
 *
 * Auth is opt-in per the BE config (identity.keycloak.enabled). When that
 * flag is off the /api/auth/* routes return 404 and we leave `user` null.
 *
 * Only a usable answer (a session, 401/403 or 404) changes the login state.
 * Without one — the gateway is unreachable, throttles (429) or fails (5xx or
 * another unexpected status) — the last known user and `enabled` stay as
 * they are, so a throttled or briefly unreachable gateway signs nobody out.
 * Before the first usable answer `enabled` reads false: a gateway that is
 * down at start-up shows the offline banner rather than the login overlay.
 * A probe without a usable answer is retried on a backoff timer (2 s, 4 s,
 * 8 s, … up to 60 s, never sooner than a Retry-After asks) until one
 * arrives, and at once when the connectivity poll finds the gateway back
 * after finding it down; when a retry is first to reach it, the poll is
 * asked to probe right away. An answer that arrives after a newer one has
 * been applied is ignored.
 *
 * The session cookie travels with every call via the API transport's
 * interceptor (`http/api-transport.ts`), like the rest of the API traffic.
 */

import {
  DestroyRef,
  Injector,
  Service,
  computed,
  effect,
  inject,
  signal,
  untracked,
} from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import type { AuthMeUnauthorizedBody } from '@polder-ai/shared-types';
import { firstValueFrom } from 'rxjs';

import { environment } from '../../environments/environment';
import { bodyCode } from '../i18n/error-texts';
import { ConnectivityService } from './connectivity.service';
import {
  AUTH_BROWSER,
  HIDDEN_VIEW,
  type LoginView,
  NO_LOGIN_MARKS,
  clearLoggedOut,
  clearLoginMarks,
  decideLoginView,
  manualView,
  markAutoLoginAttempt,
  markLoggedOut,
  readLoginMarks,
  takeAuthErrorParam,
} from './login-flow';

/** Wait before the first retry of a probe without a usable answer; it doubles per failure. */
const RETRY_BASE_MS = 2_000;
/** Longest backoff between two retries. */
const RETRY_MAX_MS = 60_000;
/** Longest Retry-After honoured, so an absurd value cannot stall the retries. */
const RETRY_AFTER_MAX_MS = 300_000;

export interface SessionUser {
  sub: string;
  username?: string;
  name?: string;
  /** First name (`given_name`), when the provider sends one. Never derived from `name`. */
  givenName?: string;
  email?: string;
  /** True when the user was a member of `keycloak.requiredGroup` at login. */
  authorized: boolean;
  /** True when the user is a member of the configured adminGroup
   *  (identity.keycloak.adminGroup). Drives the admin entry point; the
   *  backend RoleGuard is authoritative. */
  admin: boolean;
}

interface LogoutResponse {
  logoutUrl: string;
}

/** Options for {@link AuthService.refresh}. */
export interface RefreshOptions {
  /**
   * Reuse the last usable answer when it is at most this old (ms), and join
   * a probe already in flight, instead of sending a new one.
   */
  maxAgeMs?: number;
}

@Service()
export class AuthService {
  private readonly http = inject(HttpClient);
  private readonly injector = inject(Injector);
  private readonly browser = inject(AUTH_BROWSER);

  private readonly _user = signal<SessionUser | null>(null);
  /**
   * What the gateway last said about Keycloak: on (a session, 401 or 403),
   * off (404), or null while it has given no usable answer yet.
   */
  private readonly _enabled = signal<boolean | null>(null);
  private readonly _reachable = signal<boolean>(true);
  private readonly _initialized = signal<boolean>(false);
  /** Number of /me probes in flight. */
  private readonly _inFlight = signal<number>(0);

  /** Sequence number of the newest probe sent. */
  private sentSeq = 0;
  /** Sequence number of the probe whose answer the state reflects. */
  private answeredSeq = 0;
  /** When that answer arrived (epoch ms); null before the first one. */
  private answeredAt: number | null = null;
  /** The newest probe, while it is in flight. */
  private pending: Promise<SessionUser | null> | null = null;
  /** Probes in a row without a usable answer; sets the backoff. */
  private failures = 0;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  /** The connectivity poll found the gateway down since the last usable answer. */
  private gatewayDown = false;
  private readonly _loginView = signal<LoginView>(HIDDEN_VIEW);
  /** A usable answer has been applied during this page load (the login decision is made). */
  private decided = false;
  /** Raw `auth_error` the callback sent the browser back with; taken off the URL at start-up. */
  private readonly authError: string | null;

  readonly user = this._user.asReadonly();
  /**
   * True while a /me probe is in flight and the login state is still
   * unknown. A later probe leaves it false, so the login overlay and the
   * header pill keep showing the known state instead of flickering.
   */
  readonly loading = computed(() => this._inFlight() > 0 && this._enabled() === null);
  /** True when a Keycloak session is active. */
  readonly isAuthenticated = computed(() => this._user() !== null);
  /**
   * True when the BE has Keycloak enabled (the last usable answer was a
   * session, 401 or 403). False when it answered 404 — Keycloak is not
   * enabled there — and before the gateway has given any usable answer:
   * whether a login is required is unknown then, so nobody is asked to log
   * in. A later probe without a usable answer does not change it.
   */
  readonly enabled = computed(() => this._enabled() === true);
  /**
   * False while the newest /me probe got no usable answer: the gateway was
   * unreachable (status 0), throttled (429) or failing (5xx or another
   * unexpected status). The next usable answer makes it true again.
   */
  readonly reachable = this._reachable.asReadonly();
  /**
   * True once the first /me probe has settled (success, 401/403, 404 or a
   * network error). Unlike `loading`, which also starts out false, this only
   * ever goes false → true.
   */
  readonly initialized = this._initialized.asReadonly();
  /**
   * What the login overlay shows: nothing, the calm "signing you in" state
   * while the automatic login redirect is under way, or a manual login with
   * its reason. Hidden until the first usable answer.
   */
  readonly loginView = this._loginView.asReadonly();

  constructor() {
    // Before the first probe (and before the router reads the URL).
    this.authError = takeAuthErrorParam(this.browser);
    inject(DestroyRef).onDestroy(() => this.cancelRetry());
    void this.refresh();
    // No usable answer: keep the connectivity poll running (the chat page and
    // the admin shell start it anyway) and ask again as soon as it finds the gateway back
    // after finding it down, so a 401 then brings up the login overlay.
    // While the poll does reach the gateway (/me was throttled or failing),
    // the retry timer asks instead: it honours Retry-After.
    effect(() => {
      if (this._reachable()) {
        this.gatewayDown = false;
        return;
      }
      const connectivity = untracked(() => this.injector.get(ConnectivityService));
      if (!connectivity.probed()) {
        return;
      }
      const online = connectivity.online();
      const cameBack = online && this.gatewayDown;
      this.gatewayDown = !online;
      if (cameBack) {
        untracked(() => void this.probe());
      }
    });
  }

  /**
   * Probes /api/auth/me and resolves with the session user as then known:
   * the answer's user, or the last known one when the gateway gave no
   * usable answer or a newer probe's answer came first. Replaces a pending
   * retry. With `maxAgeMs` an answer at most that old is reused and a probe
   * in flight is joined, so no new request goes out for them.
   */
  refresh(options: RefreshOptions = {}): Promise<SessionUser | null> {
    const { maxAgeMs } = options;
    if (maxAgeMs === undefined) {
      return this.send();
    }
    if (this.answeredAt !== null && Date.now() - this.answeredAt <= maxAgeMs) {
      return Promise.resolve(this._user());
    }
    return this.probe();
  }

  /**
   * Send the browser to the BE login endpoint, which 302s to Keycloak.
   * Full-page navigation is required so cookies survive the cross-origin
   * redirect chain back to /api/auth/callback. A deliberate login (overlay
   * or header button), so the "just logged out" note is dropped.
   */
  login(): void {
    clearLoggedOut(this.browser);
    this.navigateToLogin();
  }

  async logout(): Promise<void> {
    // A probe still in flight must not bring the session back.
    this.answeredSeq = this.sentSeq;
    // Back from the identity provider's end-session page, show "signed
    // out" instead of signing straight back in.
    markLoggedOut(this.browser);
    try {
      const res = await firstValueFrom(
        this.http.post<LogoutResponse>(`${environment.apiBaseUrl}/api/auth/logout`, {}),
      );
      this.signedOut();
      // Navigate to Keycloak's end-session URL so the IdP-side session also
      // ends. The BE included a post_logout_redirect_uri so the user lands
      // back on the FE.
      if (res?.logoutUrl) {
        this.browser.navigate(res.logoutUrl);
      }
    } catch (err) {
      // Even on error: clear local state.
      this.signedOut();
      console.warn('[auth] logout request failed:', err);
    }
  }

  /** Local sign-out: no user, and the overlay says so. */
  private signedOut(): void {
    this._user.set(null);
    this._loginView.set(this._enabled() === true ? manualView('logged-out') : HIDDEN_VIEW);
  }

  private navigateToLogin(): void {
    this.browser.navigate(`${environment.apiBaseUrl}/api/auth/login`);
  }

  /** The newest probe while it is in flight, else a new one. */
  private probe(): Promise<SessionUser | null> {
    return this.pending ?? this.send();
  }

  /** Sends a new probe; it replaces a pending retry. */
  private send(): Promise<SessionUser | null> {
    this.cancelRetry();
    const seq = ++this.sentSeq;
    this._inFlight.update((n) => n + 1);
    const probe = this.ask(seq).finally(() => {
      this._inFlight.update((n) => n - 1);
      this._initialized.set(true);
      if (this.pending === probe) {
        this.pending = null;
      }
    });
    this.pending = probe;
    return probe;
  }

  /** Sends probe `seq` and applies its outcome; resolves with the user as then known. */
  private async ask(seq: number): Promise<SessionUser | null> {
    try {
      const user = await firstValueFrom(
        this.http.get<SessionUser>(`${environment.apiBaseUrl}/api/auth/me`),
      );
      this.answered(seq, user, true);
    } catch (err) {
      const status = err instanceof HttpErrorResponse ? err.status : 0;
      if (status === 401 || status === 403) {
        this.answered(seq, null, true, autoLoginAllowed(err), authErrorCode(err));
      } else if (status === 404) {
        // Keycloak not enabled on this BE — stay quiet, surface via flag.
        this.answered(seq, null, false);
      } else {
        // No answer (network failure, status 0) or an unusable one (429,
        // 5xx, anything else): the login state is unknown, so the last
        // known one stays.
        this.unanswered(seq, err);
      }
    }
    return this._user();
  }

  /** Applies a usable answer, unless the state already reflects a newer one. */
  private answered(
    seq: number,
    user: SessionUser | null,
    enabled: boolean,
    autoLogin = true,
    code: string | null = null,
  ): void {
    if (seq <= this.answeredSeq) {
      return;
    }
    const cameBack = !this._reachable();
    this.answeredSeq = seq;
    this.answeredAt = Date.now();
    this.failures = 0;
    this.cancelRetry();
    this._user.set(user);
    this._enabled.set(enabled);
    this._reachable.set(true);
    this.applyLoginView(user, enabled, autoLogin, code);
    if (cameBack) {
      this.nudgePoll();
    }
  }

  /**
   * Updates the login view for an applied answer and, on the first answer
   * of the page load only, starts the automatic login when that is the
   * decision. Called at most once per page load with `firstAnswer`, so there
   * is at most one automatic redirect per load even without sessionStorage.
   */
  private applyLoginView(
    user: SessionUser | null,
    enabled: boolean,
    autoLogin: boolean,
    code: string | null,
  ): void {
    const firstAnswer = !this.decided;
    this.decided = true;
    if (user) {
      clearLoginMarks(this.browser);
    }
    const now = Date.now();
    const view = decideLoginView({
      firstAnswer,
      hasSession: user !== null,
      enabled,
      reachable: this._reachable(),
      autoLogin,
      code,
      marks: firstAnswer && enabled && !user ? readLoginMarks(this.browser) : NO_LOGIN_MARKS,
      authError: this.authError,
      previous: this._loginView(),
      now,
    });
    this._loginView.set(view);
    if (firstAnswer && view.kind === 'redirecting') {
      // Noted before leaving: back here without a session within the loop
      // guard window means the automatic login does not work for this user.
      markAutoLoginAttempt(this.browser, now);
      this.navigateToLogin();
    }
  }

  /**
   * The gateway answers again, possibly before the connectivity poll (every
   * 10 s) has noticed: have it probe now, so the offline banner goes away
   * together with the login overlay coming up, and what failed to load while
   * the gateway was down loads again right away.
   */
  private nudgePoll(): void {
    const connectivity = this.injector.get(ConnectivityService);
    if (connectivity.probed() && !connectivity.online()) {
      void connectivity.probeOnce();
    }
  }

  /**
   * Notes a probe without a usable answer and schedules the next one; a
   * newer probe's outcome counts instead.
   */
  private unanswered(seq: number, err: unknown): void {
    if (seq !== this.sentSeq || seq <= this.answeredSeq) {
      return;
    }
    this._reachable.set(false);
    this.failures++;
    this.scheduleRetry(retryAfterMs(err));
  }

  /** Probes again after the backoff for this failure, or after Retry-After if that is later. */
  private scheduleRetry(retryAfter: number): void {
    this.cancelRetry();
    const backoff = Math.min(RETRY_BASE_MS * 2 ** (this.failures - 1), RETRY_MAX_MS);
    const delay = Math.max(backoff, Math.min(retryAfter, RETRY_AFTER_MAX_MS));
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      void this.probe();
    }, delay);
  }

  private cancelRetry(): void {
    if (this.retryTimer !== null) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
  }
}

/**
 * The gateway's auto-login switch from a 401/403 body of /api/auth/me
 * (identity.keycloak.autoLogin). Only an explicit `false` turns it off; a
 * missing or unparseable body keeps it on.
 */
function autoLoginAllowed(err: unknown): boolean {
  const body: unknown = err instanceof HttpErrorResponse ? err.error : null;
  if (body === null || typeof body !== 'object') {
    return true;
  }
  return (body as Partial<AuthMeUnauthorizedBody>).autoLogin !== false;
}

/** The `code` of a 401/403 body of /api/auth/me (AuthErrorCode), or null. */
function authErrorCode(err: unknown): string | null {
  const body: unknown = err instanceof HttpErrorResponse ? err.error : null;
  return bodyCode(body);
}

/**
 * The wait a 429 or 503 asks for in its Retry-After header (seconds or an
 * HTTP date), in ms; 0 without one. Cross-origin, the browser only exposes
 * the header when the gateway lists it in Access-Control-Expose-Headers.
 */
function retryAfterMs(err: unknown): number {
  const value = err instanceof HttpErrorResponse ? err.headers.get('Retry-After') : null;
  if (!value) {
    return 0;
  }
  const seconds = Number(value);
  if (Number.isFinite(seconds)) {
    return Math.max(0, seconds * 1000);
  }
  const at = Date.parse(value);
  return Number.isNaN(at) ? 0 : Math.max(0, at - Date.now());
}
