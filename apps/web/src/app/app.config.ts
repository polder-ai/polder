/**
 * Application-wide providers for the Polder web app.
 *
 * Exposes:
 *   - zoneless change detection (no zone.js): views refresh on signal
 *     writes, template and host listeners, `markForCheck()` and `AsyncPipe`
 *   - global error listeners that report uncaught errors and unhandled
 *     promise rejections to Angular's `ErrorHandler`
 *   - the (single, root-level) router
 *   - HttpClient (fetch backend, the default since v22) with `apiInterceptor`,
 *     which adds the gateway headers and cookies (see `http/api-transport.ts`)
 *   - translations (Transloco, see `i18n/provide-i18n.ts`) and the runtime
 *     branding (`services/branding.service.ts`), both loaded before the first
 *     screen renders
 *   - the start-up splash hand-off (see `services/splash-screen.service.ts`)
 *
 * Markdown rendering (marked GFM + breaks, highlight.js code highlighting,
 * see `app.highlight.ts`) needs no provider here: only the lazily loaded chat
 * route uses it, which keeps it out of the initial bundle.
 */

import { provideHttpClient, withInterceptors } from '@angular/common/http';
import {
  type ApplicationConfig,
  provideBrowserGlobalErrorListeners,
  provideZonelessChangeDetection,
} from '@angular/core';
import { provideRouter } from '@angular/router';

import { routes } from './app.routes';
import { apiInterceptor } from './http/api-transport';
import { provideI18n } from './i18n/provide-i18n';
import { provideBranding } from './services/branding.service';
import { provideSplashScreen } from './services/splash-screen.service';

export const appConfig: ApplicationConfig = {
  providers: [
    provideBrowserGlobalErrorListeners(),
    provideZonelessChangeDetection(),
    provideRouter(routes),
    provideHttpClient(withInterceptors([apiInterceptor])),
    provideI18n(),
    provideBranding(),
    provideSplashScreen(),
  ],
};
