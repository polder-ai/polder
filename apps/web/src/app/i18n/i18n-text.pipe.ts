/**
 * `{{ text | plText }}`: renders an {@link I18nText} in the active language
 * and follows language switches, by delegating to Transloco's own
 * `transloco` pipe. Nested I18nText parameters are translated first. `null`
 * renders as an empty string.
 *
 * Every text, nested ones included, gets the product name as `{{ product }}`
 * and follows a rename: the delegate translates again when its parameters
 * change. A text's own `product` parameter wins.
 */

import { ChangeDetectorRef, type OnDestroy, Pipe, type PipeTransform, inject } from '@angular/core';
import {
  TRANSLOCO_LANG,
  TRANSLOCO_SCOPE,
  TranslocoPipe,
  TranslocoService,
} from '@jsverse/transloco';

import { BrandingService } from '../services/branding.service';
import { type I18nParam, type I18nText, isI18nText } from './i18n-text';

type HashMap = Record<string, unknown>;

@Pipe({ name: 'plText', pure: false })
export class I18nTextPipe implements PipeTransform, OnDestroy {
  private readonly i18n = inject(TranslocoService);
  private readonly branding = inject(BrandingService);
  private readonly inner = new TranslocoPipe(
    this.i18n,
    inject(TRANSLOCO_SCOPE, { optional: true }) ?? undefined,
    inject(TRANSLOCO_LANG, { optional: true }) ?? undefined,
    inject(ChangeDetectorRef),
  );

  transform(text: I18nText | null | undefined): string {
    if (!text) {
      return '';
    }
    const defaults = { product: this.branding.name() };
    const params = { ...defaults, ...resolveParams(this.i18n, text.params, defaults) };
    return this.inner.transform(text.key, params) ?? '';
  }

  ngOnDestroy(): void {
    this.inner.ngOnDestroy();
  }
}

/**
 * Translates `text` once, in the active language (for code that needs a plain
 * string). `defaults` are parameters for the text and its nested ones; their
 * own parameters win.
 */
export function translateText(i18n: TranslocoService, text: I18nText, defaults?: HashMap): string {
  return i18n.translate(text.key, { ...defaults, ...resolveParams(i18n, text.params, defaults) });
}

function resolveParams(
  i18n: TranslocoService,
  params: I18nText['params'],
  defaults?: HashMap,
): HashMap | undefined {
  if (!params) {
    return undefined;
  }
  const out: HashMap = {};
  for (const [name, value] of Object.entries(params)) {
    out[name] = resolveParam(i18n, value, defaults);
  }
  return out;
}

function resolveParam(
  i18n: TranslocoService,
  value: I18nParam,
  defaults?: HashMap,
): string | number {
  return isI18nText(value) ? translateText(i18n, value, defaults) : value;
}
