/**
 * Runtime environment for Polder web, shared by every build configuration
 * (angular.json has no file replacements).
 *
 * apiBaseUrl is derived from window.location at runtime, by one rule:
 *   - the page came from the `ng serve` dev server (port DEV_SERVER_PORT):
 *     the gateway is another origin, port DEV_GATEWAY_PORT on the host the
 *     page was loaded from, with the page's scheme;
 *   - any other page was served by the gateway itself, directly
 *     (http://127.0.0.1:3000/, or any api.port) or behind a reverse proxy
 *     (https://polder.example.test/): the API is the page origin.
 * Falls back to http://127.0.0.1:3000 (the gateway's default) outside a
 * browser and on a page that is not http(s).
 */

export interface Environment {
  production: boolean;
  apiBaseUrl: string;
}

/** The parts of `window.location` the API base URL depends on. */
export type PageLocation = Pick<Location, 'protocol' | 'hostname' | 'port' | 'origin'>;

/** Port of the `ng serve` dev server; keep in step with serve.options.port in angular.json. */
export const DEV_SERVER_PORT = '4200';

/** Port of the gateway the dev server's page talks to: the default api.port. */
export const DEV_GATEWAY_PORT = '3000';

const FALLBACK_API_BASE_URL = `http://127.0.0.1:${DEV_GATEWAY_PORT}`;

export function deriveApiBaseUrl(location: PageLocation | undefined): string {
  if (!location) {
    return FALLBACK_API_BASE_URL;
  }
  const { protocol, hostname, port, origin } = location;
  if (protocol !== 'https:' && protocol !== 'http:') {
    return FALLBACK_API_BASE_URL;
  }
  // The dev server only serves the app: the gateway listens next to it.
  if (port === DEV_SERVER_PORT) {
    return `${protocol}//${hostname}:${DEV_GATEWAY_PORT}`;
  }
  // Served by the gateway (directly or through a proxy): one origin.
  return origin;
}

function pageLocation(): PageLocation | undefined {
  if (typeof window === 'undefined' || !window.location) {
    return undefined;
  }
  return window.location;
}

export const environment: Environment = {
  production: false,
  apiBaseUrl: deriveApiBaseUrl(pageLocation()),
};
