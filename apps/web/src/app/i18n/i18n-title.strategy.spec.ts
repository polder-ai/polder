/**
 * Page titles carry the runtime product name in English and Dutch, and follow
 * a new name from the settings page without a navigation.
 */

import { provideHttpClient } from '@angular/common/http';
import { provideHttpClientTesting } from '@angular/common/http/testing';
import { Component, provideZonelessChangeDetection } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { Title } from '@angular/platform-browser';
import { TitleStrategy, provideRouter } from '@angular/router';
import { RouterTestingHarness } from '@angular/router/testing';
import { TranslocoService } from '@jsverse/transloco';

import { BrandingService } from '../services/branding.service';
import { I18nTitleStrategy } from './i18n-title.strategy';

@Component({ template: '' })
class BlankPage {}

const COLORS = {
  light: { accent: '#2a7354', secondary: '#7a5810' },
  dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
};

describe('I18nTitleStrategy', () => {
  async function visit(url: string): Promise<void> {
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideRouter([
          { path: '', title: 'shell.titles.chat', component: BlankPage },
          { path: 'settings', title: 'shell.titles.adminSettings', component: BlankPage },
        ]),
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: TitleStrategy, useClass: I18nTitleStrategy },
      ],
    });
    const harness = await RouterTestingHarness.create();
    await harness.navigateByUrl(url);
  }

  const title = (): string => TestBed.inject(Title).getTitle();

  afterEach(() => {
    document.documentElement.removeAttribute('style');
    localStorage.clear();
  });

  it('names the product in English and in Dutch', async () => {
    await visit('/settings');
    TestBed.inject(BrandingService).apply({ productName: 'Acme Docs', colors: COLORS });
    expect(title()).toBe('Settings · Administration · Acme Docs');

    TestBed.inject(TranslocoService).setActiveLang('nl');
    expect(title()).toBe('Instellingen · Beheer · Acme Docs');
  });

  it('follows a saved product name at once, without a navigation', async () => {
    await visit('/');
    expect(title()).toBe('Polder AI');
    TestBed.inject(BrandingService).apply({ productName: 'Fabriek Kennis', colors: COLORS });
    expect(title()).toBe('Fabriek Kennis');
  });
});
