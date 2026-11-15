/**
 * Runtime branding: product name, logo files and brand colours.
 *
 * Read at start-up, before the first screen renders, from two places:
 *
 *   - the gateway's public `GET /api/branding` (ADR 0011): product name and
 *     colours as an admin set them in Administration → Settings, else as
 *     polder.yaml's `branding` section says. When the gateway answers, its
 *     valid fields win;
 *   - `branding.json` next to `index.html` (`public/branding.json` in the
 *     source tree, a plain file in the build output): the logo files, and the
 *     fallback name and colours while the gateway is unreachable (or answers
 *     later than BRANDING_API_TIMEOUT_MS). Operators replace it, and the
 *     images it points to, without rebuilding the app.
 *
 * A missing or invalid source, or an invalid field, keeps the next one's
 * value for that field, down to the Polder AI defaults.
 *
 * The secondary colour becomes `--pl-brand-secondary-light/-dark`, which
 * tokens.css uses for its amber accent fills (`--pl-accent-special`).
 *
 * The primary colour becomes `--pl-brand-accent-light/-dark` on `<html>`
 * (tokens.css prefers them over its defaults), together with a text colour
 * for it (`--pl-brand-on-accent-*`): white or ink, whichever contrasts more.
 * A colour below 4.5:1 against that text, or against the theme's page
 * background, is still applied, with a console warning.
 */

import { HttpClient } from '@angular/common/http';
import {
  DOCUMENT,
  type EnvironmentProviders,
  Service,
  inject,
  provideAppInitializer,
  signal,
} from '@angular/core';
import type { BrandingResponse } from '@polder-ai/shared-types';
import { firstValueFrom, timeout } from 'rxjs';

import { environment } from '../../environments/environment';

export interface Branding {
  /** Product name: logo alt text and page titles. */
  name: string;
  /** Logo with wordmark, per theme. */
  logo: { light: string; dark: string };
  /** The square mark without wordmark. */
  mark: string;
  /** Primary (accent) colour per theme, `#rrggbb`. */
  primaryColor: { light: string; dark: string };
  /** Secondary colour per theme, `#rrggbb`: the amber accent fills. */
  secondaryColor: { light: string; dark: string };
}

export const DEFAULT_BRANDING: Branding = {
  name: 'Polder AI',
  logo: { light: 'images/polder-logo.svg', dark: 'images/polder-logo-dark.svg' },
  mark: 'images/polder-mark.svg',
  primaryColor: { light: '#2A7354', dark: '#9AD3A9' },
  secondaryColor: { light: '#A87A12', dark: '#E3C26B' },
};

/** Where the operator file is served, relative to the base href. */
export const BRANDING_URL = 'branding.json';
/** The gateway's public branding (product name and colours). */
export const BRANDING_API_URL = `${environment.apiBaseUrl}/api/branding`;
/** How long the start-up waits for the gateway's branding before the file's applies. */
export const BRANDING_API_TIMEOUT_MS = 3000;

const HEX_COLOR = /^#[0-9a-f]{6}$/i;
const INK = '#1e3d31';
const WHITE = '#ffffff';
/** Page backgrounds of tokens.css, for the contrast warning. */
const PAGE_BG = { light: '#fafbf8', dark: '#111a16' } as const;

@Service()
export class BrandingService {
  private readonly http = inject(HttpClient);
  private readonly document = inject(DOCUMENT);
  private readonly state = signal<Branding>(DEFAULT_BRANDING);

  readonly branding = this.state.asReadonly();
  readonly name = (): string => this.state().name;

  /**
   * Loads `branding.json` and the gateway's branding in parallel and applies
   * them; never fails (on any error the next source, or the default, stays).
   */
  async load(): Promise<void> {
    const [file, gateway] = await Promise.all([
      this.fetch(BRANDING_URL),
      this.fetch(BRANDING_API_URL, BRANDING_API_TIMEOUT_MS),
    ]);
    this.state.set(withGatewayBranding(parseBranding(file), gateway));
    this.applyColors(this.state());
  }

  /** Applies branding the gateway just reported, e.g. after Administration → Settings saved. */
  apply(gateway: Pick<BrandingResponse, 'productName' | 'colors'>): void {
    this.state.set(withGatewayBranding(this.state(), gateway));
    this.applyColors(this.state());
  }

  private async fetch(url: string, ms?: number): Promise<unknown> {
    try {
      const get = this.http.get<unknown>(url);
      return await firstValueFrom(ms === undefined ? get : get.pipe(timeout(ms)));
    } catch {
      // Not there, unreadable, or too slow: the next source decides.
      return null;
    }
  }

  private applyColors(branding: Branding): void {
    const style = this.document.documentElement.style;
    for (const theme of ['light', 'dark'] as const) {
      const accent = branding.primaryColor[theme];
      const on = textColorOn(accent);
      style.setProperty(`--pl-brand-accent-${theme}`, accent);
      style.setProperty(`--pl-brand-on-accent-${theme}`, on);
      const onRatio = contrastRatio(accent, on);
      const bgRatio = contrastRatio(accent, PAGE_BG[theme]);
      if (onRatio < 4.5 || bgRatio < 4.5) {
        console.warn(
          `[branding] primaryColor.${theme} ${accent}: ${onRatio.toFixed(1)}:1 for text on it, ` +
            `${bgRatio.toFixed(1)}:1 as text on the page; WCAG AA needs 4.5:1.`,
        );
      }
      style.setProperty(`--pl-brand-secondary-${theme}`, branding.secondaryColor[theme]);
    }
  }
}

/** Loads the branding before the first screen renders. */
export function provideBranding(): EnvironmentProviders {
  return provideAppInitializer(() => inject(BrandingService).load());
}

/** Takes the valid fields of an operator file; everything else keeps its default. */
export function parseBranding(raw: unknown): Branding {
  const src = isRecord(raw) ? raw : {};
  const logo = isRecord(src['logo']) ? src['logo'] : {};
  const color = isRecord(src['primaryColor']) ? src['primaryColor'] : {};
  const secondary = isRecord(src['secondaryColor']) ? src['secondaryColor'] : {};
  return {
    name: text(src['name'], DEFAULT_BRANDING.name),
    logo: {
      light: assetUrl(logo['light'], DEFAULT_BRANDING.logo.light),
      dark: assetUrl(logo['dark'], DEFAULT_BRANDING.logo.dark),
    },
    mark: assetUrl(src['mark'], DEFAULT_BRANDING.mark),
    primaryColor: {
      light: hexColor(color['light'], DEFAULT_BRANDING.primaryColor.light),
      dark: hexColor(color['dark'], DEFAULT_BRANDING.primaryColor.dark),
    },
    secondaryColor: {
      light: hexColor(secondary['light'], DEFAULT_BRANDING.secondaryColor.light),
      dark: hexColor(secondary['dark'], DEFAULT_BRANDING.secondaryColor.dark),
    },
  };
}

/**
 * `base` with the valid fields of the gateway's branding (BrandingResponse)
 * on top: product name and colours. Logos stay the file's.
 */
export function withGatewayBranding(base: Branding, raw: unknown): Branding {
  if (!isRecord(raw)) return base;
  const colors = isRecord(raw['colors']) ? raw['colors'] : {};
  const theme = (name: 'light' | 'dark'): Record<string, unknown> =>
    isRecord(colors[name]) ? colors[name] : {};
  const light = theme('light');
  const dark = theme('dark');
  return {
    ...base,
    name: text(raw['productName'], base.name),
    primaryColor: {
      light: hexColor(light['accent'], base.primaryColor.light),
      dark: hexColor(dark['accent'], base.primaryColor.dark),
    },
    secondaryColor: {
      light: hexColor(light['secondary'], base.secondaryColor.light),
      dark: hexColor(dark['secondary'], base.secondaryColor.dark),
    },
  };
}

/** White or ink, whichever contrasts more with `hex`. */
export function textColorOn(hex: string): string {
  return contrastRatio(hex, WHITE) >= contrastRatio(hex, INK) ? WHITE : INK;
}

/** WCAG 2 contrast ratio of two `#rrggbb` colours. */
export function contrastRatio(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

function luminance(hex: string): number {
  const channel = (i: number): number => {
    const c = parseInt(hex.slice(1 + i * 2, 3 + i * 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * channel(0) + 0.7152 * channel(1) + 0.0722 * channel(2);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function text(value: unknown, fallback: string): string {
  return typeof value === 'string' && value.trim() !== '' ? value.trim().slice(0, 60) : fallback;
}

function hexColor(value: unknown, fallback: string): string {
  return typeof value === 'string' && HEX_COLOR.test(value.trim()) ? value.trim() : fallback;
}

/**
 * A logo URL: a path on the web app's own origin, relative (`images/x.svg`)
 * or absolute (`/brand/x.svg`). URLs with a scheme or another host are
 * refused: the app is local-first and loads nothing from elsewhere.
 */
function assetUrl(value: unknown, fallback: string): string {
  if (typeof value !== 'string' || value.trim() === '') {
    return fallback;
  }
  const url = value.trim();
  return /^[a-z][a-z0-9+.-]*:/i.test(url) || url.startsWith('//') || url.includes('\\')
    ? fallback
    : url;
}
