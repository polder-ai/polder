/**
 * Runtime branding from the gateway (`GET /api/branding`) over
 * `branding.json`: valid fields win, anything else keeps the next source's
 * value, down to the Polder AI default; the colours become the --pl-brand-*
 * custom properties on <html>, with a readable text colour on the primary.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';

import {
  BRANDING_API_URL,
  BRANDING_URL,
  BrandingService,
  DEFAULT_BRANDING,
  contrastRatio,
  parseBranding,
  textColorOn,
  withGatewayBranding,
} from './branding.service';

describe('parseBranding', () => {
  it('takes valid fields', () => {
    expect(
      parseBranding({
        name: '  Example Works ',
        logo: { light: 'brand/logo.svg', dark: '/brand/logo-dark.svg' },
        mark: 'brand/mark.svg',
        primaryColor: { light: '#1D4ED8', dark: '#93C5FD' },
        secondaryColor: { light: '#7C2D12', dark: '#FDBA74' },
      }),
    ).toEqual({
      name: 'Example Works',
      logo: { light: 'brand/logo.svg', dark: '/brand/logo-dark.svg' },
      mark: 'brand/mark.svg',
      primaryColor: { light: '#1D4ED8', dark: '#93C5FD' },
      secondaryColor: { light: '#7C2D12', dark: '#FDBA74' },
    });
  });

  it('keeps the default for anything missing or invalid', () => {
    expect(parseBranding(null)).toEqual(DEFAULT_BRANDING);
    expect(parseBranding([])).toEqual(DEFAULT_BRANDING);
    expect(
      parseBranding({
        name: '',
        logo: { light: 'javascript:alert(1)', dark: 'https://cdn.example.test/logo.svg' },
        mark: '//cdn.example.test/mark.svg',
        primaryColor: { light: 'red', dark: '#12345' },
      }),
    ).toEqual(DEFAULT_BRANDING);
  });
});

describe('withGatewayBranding', () => {
  it('takes the gateway’s name and colours, keeps the logos', () => {
    const base = parseBranding({ name: 'File Name', logo: { light: 'brand/l.svg' } });
    expect(
      withGatewayBranding(base, {
        productName: 'Acme Docs',
        colors: {
          light: { accent: '#112233', secondary: '#445566' },
          dark: { accent: '#778899', secondary: '#aabbcc' },
        },
        assistantName: 'Fien',
      }),
    ).toEqual({
      ...base,
      name: 'Acme Docs',
      primaryColor: { light: '#112233', dark: '#778899' },
      secondaryColor: { light: '#445566', dark: '#aabbcc' },
    });
  });

  it('keeps the base for anything missing or invalid', () => {
    const base = parseBranding({ name: 'File Name' });
    expect(withGatewayBranding(base, null)).toEqual(base);
    expect(
      withGatewayBranding(base, { productName: ' ', colors: { light: { accent: 'red' } } }),
    ).toEqual(base);
  });
});

describe('contrast helpers', () => {
  it('computes WCAG contrast ratios', () => {
    expect(contrastRatio('#ffffff', '#000000')).toBeCloseTo(21, 5);
    expect(contrastRatio('#2a7354', '#ffffff')).toBeGreaterThan(4.5);
  });

  it('puts white on a dark fill and ink on a light one', () => {
    expect(textColorOn('#2a7354')).toBe('#ffffff');
    expect(textColorOn('#9ad3a9')).toBe('#1e3d31');
  });
});

describe('BrandingService', () => {
  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
  });

  afterEach(() => {
    const style = document.documentElement.style;
    for (const name of ['accent', 'on-accent', 'secondary']) {
      style.removeProperty(`--pl-brand-${name}-light`);
      style.removeProperty(`--pl-brand-${name}-dark`);
    }
  });

  it('applies the operator colours as custom properties on <html>', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const svc = TestBed.inject(BrandingService);
    const loading = svc.load();
    const http = TestBed.inject(HttpTestingController);
    http
      .expectOne(BRANDING_URL)
      .flush({ name: 'Example Works', primaryColor: { light: '#1d4ed8', dark: '#fde68a' } });
    gatewayDown(http);
    await loading;

    const style = document.documentElement.style;
    expect(svc.name()).toBe('Example Works');
    expect(style.getPropertyValue('--pl-brand-accent-light')).toBe('#1d4ed8');
    expect(style.getPropertyValue('--pl-brand-on-accent-light')).toBe('#ffffff');
    expect(style.getPropertyValue('--pl-brand-accent-dark')).toBe('#fde68a');
    expect(style.getPropertyValue('--pl-brand-on-accent-dark')).toBe('#1e3d31');
    expect(warn).not.toHaveBeenCalled();
    warn.mockRestore();
  });

  it('warns about a colour below 4.5:1 but still applies it', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const loading = TestBed.inject(BrandingService).load();
    const http = TestBed.inject(HttpTestingController);
    http.expectOne(BRANDING_URL).flush({ primaryColor: { light: '#9ad3a9' } });
    gatewayDown(http);
    await loading;

    expect(document.documentElement.style.getPropertyValue('--pl-brand-accent-light')).toBe(
      '#9ad3a9',
    );
    expect(warn).toHaveBeenCalledWith(expect.stringContaining('primaryColor.light'));
    warn.mockRestore();
  });

  it('keeps the defaults without an operator file or a gateway', async () => {
    const svc = TestBed.inject(BrandingService);
    const loading = svc.load();
    const http = TestBed.inject(HttpTestingController);
    http.expectOne(BRANDING_URL).flush('not found', { status: 404, statusText: 'Not Found' });
    gatewayDown(http);
    await loading;

    expect(svc.branding()).toEqual(DEFAULT_BRANDING);
    expect(svc.name()).toBe('Polder AI');
    expect(document.documentElement.style.getPropertyValue('--pl-brand-accent-light')).toBe(
      DEFAULT_BRANDING.primaryColor.light,
    );
  });

  it('prefers the gateway’s name and colours over the file, and applies the secondary colour', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const svc = TestBed.inject(BrandingService);
    const loading = svc.load();
    const http = TestBed.inject(HttpTestingController);
    http.expectOne(BRANDING_URL).flush({ name: 'File Name', mark: 'brand/mark.svg' });
    http.expectOne(BRANDING_API_URL).flush({
      productName: 'Acme Docs',
      colors: {
        light: { accent: '#1d4ed8', secondary: '#7c2d12' },
        dark: { accent: '#fde68a', secondary: '#fdba74' },
      },
      assistantName: 'Fien',
    });
    await loading;

    expect(svc.name()).toBe('Acme Docs');
    expect(svc.branding().mark).toBe('brand/mark.svg');
    const style = document.documentElement.style;
    expect(style.getPropertyValue('--pl-brand-accent-light')).toBe('#1d4ed8');
    expect(style.getPropertyValue('--pl-brand-secondary-light')).toBe('#7c2d12');
    expect(style.getPropertyValue('--pl-brand-secondary-dark')).toBe('#fdba74');
    warn.mockRestore();
  });

  it('falls back to the file while the gateway is down', async () => {
    const svc = TestBed.inject(BrandingService);
    const loading = svc.load();
    const http = TestBed.inject(HttpTestingController);
    http.expectOne(BRANDING_URL).flush({ name: 'File Name' });
    gatewayDown(http);
    await loading;
    expect(svc.name()).toBe('File Name');
  });

  it('applies branding the settings page saved, at once', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const svc = TestBed.inject(BrandingService);
    svc.apply({
      productName: 'Saved Name',
      colors: {
        light: { accent: '#123456', secondary: '#654321' },
        dark: { accent: '#abcdef', secondary: '#fedcba' },
      },
    });
    expect(svc.name()).toBe('Saved Name');
    expect(document.documentElement.style.getPropertyValue('--pl-brand-accent-dark')).toBe(
      '#abcdef',
    );
    warn.mockRestore();
  });
});

/** The gateway's branding call fails as a refused connection would. */
function gatewayDown(http: HttpTestingController): void {
  http.expectOne(BRANDING_API_URL).error(new ProgressEvent('error'));
}
