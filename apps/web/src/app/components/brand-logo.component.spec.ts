/**
 * The logo follows the theme (light and dark file) and the runtime branding
 * (file names and product name from branding.json); an uploaded logo serves
 * both themes.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';

import {
  BRANDING_API_URL,
  BRANDING_URL,
  BrandingService,
  logoAssetUrl,
} from '../services/branding.service';
import { ThemeService } from '../services/theme.service';
import { BrandLogoComponent, type BrandLogoVariant } from './brand-logo.component';

describe('BrandLogoComponent', () => {
  beforeEach(() => {
    TestBed.configureTestingModule({
      imports: [BrandLogoComponent],
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
  });

  function render(variant?: BrandLogoVariant) {
    const fix = TestBed.createComponent(BrandLogoComponent);
    if (variant) {
      fix.componentRef.setInput('variant', variant);
    }
    fix.detectChanges();
    return { fix, el: fix.nativeElement as HTMLElement };
  }

  it('renders the light logo with the product name as its accessible name', () => {
    TestBed.inject(ThemeService).set('light');
    const img = render().el.querySelector('img');
    expect(img?.getAttribute('src')).toBe('images/polder-logo.svg');
    expect(img?.getAttribute('alt')).toBe('Polder AI');
  });

  it('switches to the dark logo with the theme', () => {
    const theme = TestBed.inject(ThemeService);
    theme.set('light');
    const { fix, el } = render();
    theme.set('dark');
    fix.detectChanges();
    expect(el.querySelector('img')?.getAttribute('src')).toBe('images/polder-logo-dark.svg');
  });

  it('uses the files and name of the operator branding', async () => {
    TestBed.inject(ThemeService).set('light');
    const loading = TestBed.inject(BrandingService).load();
    const http = TestBed.inject(HttpTestingController);
    http.expectOne(BRANDING_URL).flush({
      name: 'Example Works',
      logo: { light: 'brand/logo.svg', dark: 'javascript:alert(1)' },
    });
    // The gateway is down: the file's name stays.
    http.expectOne(BRANDING_API_URL).error(new ProgressEvent('error'));
    await loading;
    const img = render().el.querySelector('img');
    expect(img?.getAttribute('src')).toBe('brand/logo.svg');
    expect(img?.getAttribute('alt')).toBe('Example Works');
  });

  it('shows the uploaded logo in both themes, without the default size attributes', () => {
    const theme = TestBed.inject(ThemeService);
    theme.set('light');
    const logoId = 'c'.repeat(32);
    TestBed.inject(BrandingService).apply({
      productName: 'Acme Docs',
      colors: {
        light: { accent: '#2a7354', secondary: '#7a5810' },
        dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
      },
      logoId,
    });
    const { fix, el } = render();
    const img = el.querySelector('img') as HTMLImageElement;
    expect(img.getAttribute('src')).toBe(logoAssetUrl(logoId, 'logo'));
    expect(img.getAttribute('alt')).toBe('Acme Docs');
    expect(img.classList.contains('uploaded')).toBe(true);
    expect(img.hasAttribute('width')).toBe(false);
    theme.set('dark');
    fix.detectChanges();
    expect(img.getAttribute('src')).toBe(logoAssetUrl(logoId, 'logo'));
  });

  it('marks the compact variant', () => {
    expect(render('compact').el.classList.contains('compact')).toBe(true);
    expect(render().el.classList.contains('compact')).toBe(false);
  });
});
