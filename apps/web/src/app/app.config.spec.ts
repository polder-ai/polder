/**
 * Spec for the application-wide providers (`appConfig`).
 *
 * The API transport's interceptor gives every HttpClient request to the
 * gateway its cookies (`withCredentials`), an `X-Request-ID` and the
 * `X-User-Id`. `http/api-transport.spec.ts` tests the interceptor on its
 * own; this spec checks that the app actually registers it, by building
 * the real `appConfig.providers` with only the HTTP backend swapped for
 * HttpTestingController. With a bare `provideHttpClient()` in
 * `app.config.ts` it fails. It also checks the start-up loads: the
 * translations of the start language (one file per area, without gateway
 * headers) and the runtime branding (the file without gateway headers, the
 * gateway's public branding with them).
 *
 * Portable on purpose: plain describe/it/expect, no runner-specific spies.
 */

import { HttpClient } from '@angular/common/http';
import {
  HttpTestingController,
  type TestRequest,
  provideHttpClientTesting,
} from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';

import { environment } from '../environments/environment';
import { appConfig } from './app.config';
import { I18N_AREAS } from './i18n/i18n.config';
import { BRANDING_API_URL, BRANDING_URL } from './services/branding.service';

const API = environment.apiBaseUrl;
const STORAGE_KEY = 'polder.uid';
const OTHER_HOST = 'https://example.invalid/data.json';
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

describe('appConfig', () => {
  let http: HttpClient;
  let backend: HttpTestingController;
  /** The session probe AuthService sends at start-up (via the splash hand-off). */
  let sessionProbe: TestRequest;
  /** The translation files of the start language, one per area. */
  let translationLoads: TestRequest[];
  let brandingLoad: TestRequest;
  let gatewayBrandingLoad: TestRequest;

  beforeEach(() => {
    localStorage.setItem(STORAGE_KEY, 'uid-config');
    localStorage.setItem('polder.lang', 'en');
    TestBed.configureTestingModule({
      providers: [...appConfig.providers, provideHttpClientTesting()],
    });
    http = TestBed.inject(HttpClient);
    backend = TestBed.inject(HttpTestingController);
    translationLoads = I18N_AREAS.map((area) => backend.expectOne(`i18n/en/${area}.json`));
    for (const req of translationLoads) {
      req.flush({});
    }
    brandingLoad = backend.expectOne(BRANDING_URL);
    brandingLoad.flush({ name: 'Polder AI' });
    gatewayBrandingLoad = backend.expectOne(BRANDING_API_URL);
    gatewayBrandingLoad.flush({ productName: 'Polder AI' });
    sessionProbe = backend.expectOne(`${API}/api/auth/me`);
    // Sign-in off: no retries, nothing else in flight.
    sessionProbe.flush(null, { status: 404, statusText: 'Not Found' });
  });

  afterEach(() => {
    backend.verify();
    localStorage.removeItem(STORAGE_KEY);
    localStorage.removeItem('polder.lang');
  });

  function expectGatewayHeaders(req: TestRequest): void {
    expect(req.request.withCredentials).toBe(true);
    expect(req.request.headers.get('X-Request-ID')).toMatch(UUID);
    expect(req.request.headers.get('X-User-Id')).toBe('uid-config');
  }

  it('sends cookies, a request id and the user id with an HttpClient request to the API', () => {
    http.get(`${API}/api/threads`).subscribe();
    const req = backend.expectOne(`${API}/api/threads`);

    expectGatewayHeaders(req);
    req.flush({ threads: [] });
  });

  it('does the same for the session probe at start-up', () => {
    expectGatewayHeaders(sessionProbe);
  });

  it('does the same for the gateway branding at start-up', () => {
    expectGatewayHeaders(gatewayBrandingLoad);
  });

  it('loads the translations and the branding from the web app itself, without gateway headers', () => {
    for (const req of [...translationLoads, brandingLoad]) {
      expect(req.request.method).toBe('GET');
      expect(req.request.withCredentials).toBe(false);
      expect(req.request.headers.has('X-User-Id')).toBe(false);
    }
  });

  it('sends none of them to another host', () => {
    http.get(OTHER_HOST).subscribe();
    const req = backend.expectOne(OTHER_HOST);

    expect(req.request.withCredentials).toBe(false);
    expect(req.request.headers.has('X-Request-ID')).toBe(false);
    expect(req.request.headers.has('X-User-Id')).toBe(false);
    req.flush({});
  });
});
