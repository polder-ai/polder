/**
 * The i18n plumbing: the start language, the per-area loader, the language
 * service (`<html lang>`, the stored choice) and the `plText` pipe.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { Component, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { TranslocoService } from '@jsverse/transloco';
import { firstValueFrom } from 'rxjs';

import { I18N_AREAS, LANG_STORAGE_KEY, resolveLang } from './i18n.config';
import { type I18nText, i18nText } from './i18n-text';
import { I18nTextPipe, translateText } from './i18n-text.pipe';
import { LanguageService } from './language.service';
import { AreaTranslationLoader, mergeAreas } from './translation-loader';

describe('resolveLang', () => {
  it('prefers a stored choice the app ships', () => {
    expect(resolveLang('nl', ['en-US'])).toBe('nl');
    expect(resolveLang('en', ['nl-NL'])).toBe('en');
  });

  it('then takes the first browser language the app ships, by its base', () => {
    expect(resolveLang(null, ['de-DE', 'nl-BE', 'en'])).toBe('nl');
    expect(resolveLang('fr', ['NL'])).toBe('nl');
  });

  it('falls back to English', () => {
    expect(resolveLang(null, [])).toBe('en');
    expect(resolveLang('xx', ['de', 'fr-CA'])).toBe('en');
  });
});

describe('AreaTranslationLoader', () => {
  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [provideHttpClient(), provideHttpClientTesting()],
    });
  });

  it('loads one file per area and puts each under its area name', async () => {
    const loading = firstValueFrom(TestBed.inject(AreaTranslationLoader).getTranslation('nl'));
    const http = TestBed.inject(HttpTestingController);
    for (const area of I18N_AREAS) {
      http
        .expectOne(`i18n/nl/${area}.json`)
        .flush(area === 'shell' ? { header: { title: 'Werkruimte' } } : {});
    }
    const translation = await loading;
    expect(Object.keys(translation)).toEqual([...I18N_AREAS]);
    expect(translation['shell']).toEqual({ header: { title: 'Werkruimte' } });
    http.verify();
  });

  it('leaves an area empty when its file does not load', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const loading = firstValueFrom(TestBed.inject(AreaTranslationLoader).getTranslation('en'));
    const http = TestBed.inject(HttpTestingController);
    for (const area of I18N_AREAS) {
      const req = http.expectOne(`i18n/en/${area}.json`);
      if (area === 'chat') {
        req.flush('missing', { status: 404, statusText: 'Not Found' });
      } else {
        req.flush({ x: area });
      }
    }
    const translation = await loading;
    expect(translation['chat']).toEqual({});
    expect(translation['admin']).toEqual({ x: 'admin' });
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });

  it('merges partial files into every area', () => {
    expect(mergeAreas({ shell: { a: 'b' } })).toEqual({
      common: {},
      shell: { a: 'b' },
      chat: {},
      admin: {},
      auth: {},
      errors: {},
      setup: {},
      projects: {},
    });
  });
});

describe('LanguageService', () => {
  afterEach(() => {
    localStorage.removeItem(LANG_STORAGE_KEY);
    document.documentElement.lang = '';
  });

  it('follows the active language on <html lang> and stores an explicit choice', async () => {
    const language = TestBed.inject(LanguageService);
    TestBed.tick();
    expect(language.lang()).toBe('en');
    expect(document.documentElement.lang).toBe('en');

    language.set('nl');
    TestBed.tick();
    expect(TestBed.inject(TranslocoService).getActiveLang()).toBe('nl');
    expect(language.lang()).toBe('nl');
    expect(document.documentElement.lang).toBe('nl');
    expect(localStorage.getItem(LANG_STORAGE_KEY)).toBe('nl');
  });

  it('keeps working when storage is unavailable', () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('blocked');
    });
    const language = TestBed.inject(LanguageService);
    expect(() => language.set('nl')).not.toThrow();
    expect(TestBed.inject(TranslocoService).getActiveLang()).toBe('nl');
    setItem.mockRestore();
  });
});

@Component({
  imports: [I18nTextPipe],
  template: `<p>{{ text() | plText }}</p>`,
})
class TextHost {
  readonly text = signal<I18nText | null>(null);
}

describe('plText', () => {
  it('translates nested parameters first and follows a language switch', async () => {
    const fixture = TestBed.createComponent(TextHost);
    fixture.componentInstance.text.set(
      i18nText('errors.access.source_not_granted', {
        source: i18nText('common.sources.filesystem'),
      }),
    );
    fixture.detectChanges();
    const p = (fixture.nativeElement as HTMLElement).querySelector('p')!;
    expect(p.textContent).toBe(
      'Your role does not give access to the source Files. Ask an administrator for access.',
    );

    TestBed.inject(LanguageService).set('nl');
    await fixture.whenStable();
    fixture.detectChanges();
    expect(p.textContent).toBe(
      'Je rol geeft geen toegang tot de bron Bestanden. Vraag de beheerder om toegang.',
    );
  });

  it('gives nested texts the product name too', () => {
    const fixture = TestBed.createComponent(TextHost);
    fixture.componentInstance.text.set(
      i18nText('errors.admin.field', {
        message: i18nText('errors.api.fusion_unavailable'),
        field: 'name',
      }),
    );
    fixture.detectChanges();
    expect((fixture.nativeElement as HTMLElement).querySelector('p')!.textContent).toMatch(
      /^Polder AI is still starting/,
    );
  });

  it('renders null as nothing', () => {
    const fixture = TestBed.createComponent(TextHost);
    fixture.detectChanges();
    expect((fixture.nativeElement as HTMLElement).querySelector('p')!.textContent).toBe('');
  });

  it('has a plain-string twin for code', () => {
    const text = i18nText('errors.chat.agentSkipped', { source: i18nText('common.sources.jira') });
    expect(translateText(TestBed.inject(TranslocoService), text)).toBe('Source Jira was skipped.');
  });
});
