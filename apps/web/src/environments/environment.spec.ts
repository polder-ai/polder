/**
 * Unit tests for the runtime API base URL.
 *
 * A page the gateway served (directly on its own port, or behind a reverse
 * proxy) talks to its own origin; the `ng serve` dev server page (:4200)
 * talks to the gateway on :3000 of the same host.
 */

import { DEV_SERVER_PORT, deriveApiBaseUrl, type PageLocation } from './environment';

function page(url: string): PageLocation {
  const { protocol, hostname, port, origin } = new URL(url);
  return { protocol, hostname, port, origin };
}

describe('deriveApiBaseUrl', () => {
  describe('a page the gateway served uses its own origin', () => {
    it('on the gateway itself (the default http://127.0.0.1:3000/)', () => {
      expect(deriveApiBaseUrl(page('http://127.0.0.1:3000/'))).toBe('http://127.0.0.1:3000');
      expect(deriveApiBaseUrl(page('http://127.0.0.1:3000/admin/roles'))).toBe(
        'http://127.0.0.1:3000',
      );
    });

    it('on a gateway with another port or host', () => {
      expect(deriveApiBaseUrl(page('http://localhost:3100/'))).toBe('http://localhost:3100');
      expect(deriveApiBaseUrl(page('https://192.0.2.10:3443/'))).toBe('https://192.0.2.10:3443');
    });

    it('behind a reverse proxy on the default https port', () => {
      expect(deriveApiBaseUrl(page('https://polder.example.test/'))).toBe(
        'https://polder.example.test',
      );
    });

    it('treats an explicit :443 like the default port', () => {
      // URL normalises the default port away, as browsers do for location.port.
      expect(deriveApiBaseUrl(page('https://polder.example.test:443/chat'))).toBe(
        'https://polder.example.test',
      );
    });
  });

  describe('the dev server page talks to the gateway on :3000', () => {
    it('keeps the page host and scheme', () => {
      expect(DEV_SERVER_PORT).toBe('4200');
      expect(deriveApiBaseUrl(page('http://127.0.0.1:4200/'))).toBe('http://127.0.0.1:3000');
      expect(deriveApiBaseUrl(page('https://192.0.2.10:4200/'))).toBe('https://192.0.2.10:3000');
    });
  });

  it('falls back to the loopback gateway without a location', () => {
    expect(deriveApiBaseUrl(undefined)).toBe('http://127.0.0.1:3000');
  });

  it('does not treat a non-http page (about:blank) as same-origin', () => {
    const blank = { protocol: 'about:', hostname: '', port: '', origin: 'null' };
    expect(deriveApiBaseUrl(blank)).toBe('http://127.0.0.1:3000');
  });
});
