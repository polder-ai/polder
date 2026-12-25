/**
 * Runtime branding: product name, logo files and brand colours.
 *
 * Read at start-up, before the first screen renders, from two places:
 *
 *   - the gateway's public `GET /api/branding` (ADR 0011): product name and
 *     colours as an admin set them in Administration → Settings, else as
 *     polder.yaml's `branding` section says, and the id of an uploaded logo
 *     (ADR 0012), and whether the cow shows on the start screen. When the
 *     gateway answers, its valid fields win;
 *   - `branding.json` next to `index.html` (`public/branding.json` in the
 *     source tree, a plain file in the build output): the logo files, and the
 *     fallback name and colours while the gateway is unreachable (or answers
 *     later than BRANDING_API_TIMEOUT_MS). Operators replace it, and the
 *     images it points to, without rebuilding the app.
 *
 * A missing or invalid source, or an invalid field, keeps the next one's
 * value for that field, down to the Polder AI defaults.
 *
 * Per theme, the colours become custom properties on `<html>` that
 * tokens.css prefers over its defaults (brandingVars):
 *   - the primary colour `--pl-brand-accent-*`, with a text colour for it
 *     (`--pl-brand-on-accent-*`: white or ink, else a near-black);
 *   - the secondary colour `--pl-brand-secondary-*` (`--pl-accent-special`);
 *   - the neutrals derived from the primary colour's hue
 *     (`--pl-brand-bg-*`, `-bg-muted-*`, `-hover-*`, `-border-*`, `-fg-*`,
 *     `-fg-muted-*`; see palette.util.ts).
 * The settings page and the gateway refuse a palette below the WCAG AA gate
 * of palette.util.ts; one from branding.json or polder.yaml is still
 * applied, with a console warning.
 *
 * An uploaded logo (`logoId`) replaces the logo files of branding.json in
 * both themes (logoAssetUrl), and the favicon links in <head>: the PNG
 * favicons and the apple-touch icon of its set, else the defaults again.
 *
 * The product name also becomes the accessible name of the start-up splash.
 *
 * No flash of the default brand: whenever the gateway reported the branding,
 * the product name, those properties and the logo id (only the id, never a
 * URL) are cached in localStorage (BRANDING_CACHE_KEY), and
 * `public/theme-init.js` applies them before the first paint of the next
 * visit.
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
import { type BrandingResponse, LOGO_ID_PATTERN, type LogoVariant } from '@polder-ai/shared-types';
import {
  BehaviorSubject,
  type Observable,
  distinctUntilChanged,
  firstValueFrom,
  timeout,
} from 'rxjs';

import { environment } from '../../environments/environment';
import {
  DEFAULT_PALETTE,
  PALETTE_THEMES,
  checkTheme,
  formatRatio,
  type Neutrals,
  type PaletteTheme,
  type ThemeColors,
} from './palette.util';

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
  /** The uploaded logo's asset id (both themes); null: the logo files above. */
  logoId: string | null;
  /**
   * The cow may show on the start screen (`branding.mascot`). False until the
   * gateway has answered: she never shows where an administrator turned her off.
   */
  mascot: boolean;
}

export const DEFAULT_BRANDING: Branding = {
  name: 'Polder AI',
  logo: { light: 'images/polder-logo.svg', dark: 'images/polder-logo-dark.svg' },
  mark: 'images/polder-mark.svg',
  primaryColor: { light: DEFAULT_PALETTE.light.accent, dark: DEFAULT_PALETTE.dark.accent },
  secondaryColor: {
    light: DEFAULT_PALETTE.light.secondary,
    dark: DEFAULT_PALETTE.dark.secondary,
  },
  logoId: null,
  mascot: false,
};

/** Where the operator file is served, relative to the base href. */
export const BRANDING_URL = 'branding.json';
/** The gateway's public branding (product name and colours). */
export const BRANDING_API_URL = `${environment.apiBaseUrl}/api/branding`;
/** How long the start-up waits for the gateway's branding before the file's applies. */
export const BRANDING_API_TIMEOUT_MS = 3000;

/**
 * The localStorage key of the last branding the gateway reported, read by
 * `public/theme-init.js` before the first paint: `{ name, vars, logoId? }`,
 * where `vars` maps `--pl-brand-*` properties to `#rrggbb` and `logoId` is
 * the uploaded logo's asset id. Keep in sync.
 */
export const BRANDING_CACHE_KEY = 'polder.branding';

/** The favicon and apple-touch icon of index.html, used while no logo is uploaded. */
export const DEFAULT_FAVICON = 'favicon.svg';
export const DEFAULT_TOUCH_ICON = 'apple-touch-icon.png';

/** The URL of `variant` of the uploaded logo `id` (GET /api/branding/assets/...). */
export function logoAssetUrl(id: string, variant: LogoVariant): string {
  return `${environment.apiBaseUrl}/api/branding/assets/${id}/${variant}.png`;
}

const HEX_COLOR = /^#[0-9a-f]{6}$/i;

/** The derived neutrals that become custom properties, by their property name. */
const NEUTRAL_VARS: Readonly<Record<string, keyof Neutrals>> = {
  bg: 'bg',
  'bg-muted': 'bgMuted',
  hover: 'hover',
  border: 'border',
  fg: 'fg',
  'fg-muted': 'fgMuted',
};

@Service()
export class BrandingService {
  private readonly http = inject(HttpClient);
  private readonly document = inject(DOCUMENT);
  private readonly state = signal<Branding>(DEFAULT_BRANDING);
  private readonly names = new BehaviorSubject<string>(DEFAULT_BRANDING.name);

  readonly branding = this.state.asReadonly();
  readonly name = (): string => this.state().name;
  /** The product name now and after every change, synchronously (page titles). */
  readonly name$: Observable<string> = this.names.pipe(distinctUntilChanged());

  /**
   * Loads `branding.json` and the gateway's branding in parallel and applies
   * them; never fails (on any error the next source, or the default, stays).
   */
  async load(): Promise<void> {
    const [file, gateway] = await Promise.all([
      this.fetch(BRANDING_URL),
      this.fetch(BRANDING_API_URL, BRANDING_API_TIMEOUT_MS),
    ]);
    this.set(withGatewayBranding(parseBranding(file), gateway));
    // Only what the gateway said is worth remembering: with the gateway down, the
    // cache keeps the last branding it reported.
    if (gateway !== null) this.remember(this.state());
  }

  /**
   * Applies branding the gateway just reported, e.g. after Administration →
   * Settings saved or a logo upload. `logoId` absent means the default logo,
   * as in GET /api/branding: pass the one of the settings answer along.
   */
  apply(gateway: Pick<BrandingResponse, 'productName' | 'colors' | 'logoId' | 'mascot'>): void {
    this.set(withGatewayBranding(this.state(), gateway));
    this.remember(this.state());
  }

  private set(branding: Branding): void {
    this.state.set(branding);
    this.names.next(branding.name);
    this.applyColors(branding);
    this.applyIcons(branding.logoId);
    // The start-up splash of index.html, while it is still on screen.
    this.document.getElementById('splash-screen')?.setAttribute('aria-label', branding.name);
  }

  /** The favicon links in <head>: the uploaded set's PNGs, or the defaults of index.html. */
  private applyIcons(logoId: string | null): void {
    const head = this.document.head;
    if (!head) return;
    for (const link of Array.from(head.querySelectorAll('link[rel="icon"]'))) link.remove();
    const link = (attrs: Record<string, string>): HTMLLinkElement => {
      const el = this.document.createElement('link');
      for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, value);
      return el;
    };
    if (logoId === null) {
      head.append(link({ rel: 'icon', type: 'image/svg+xml', href: DEFAULT_FAVICON }));
    } else {
      for (const [size, variant] of [
        ['16x16', 'favicon-16'],
        ['32x32', 'favicon-32'],
      ] as const) {
        head.append(
          link({
            rel: 'icon',
            type: 'image/png',
            sizes: size,
            href: logoAssetUrl(logoId, variant),
          }),
        );
      }
    }
    let touch = head.querySelector('link[rel="apple-touch-icon"]');
    if (touch === null) {
      touch = link({ rel: 'apple-touch-icon' });
      head.append(touch);
    }
    touch.setAttribute(
      'href',
      logoId === null ? DEFAULT_TOUCH_ICON : logoAssetUrl(logoId, 'apple-touch-icon'),
    );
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
    for (const [name, value] of Object.entries(brandingVars(branding))) {
      style.setProperty(name, value);
    }
    for (const theme of PALETTE_THEMES) {
      const report = checkTheme(theme, colorsOf(branding, theme));
      const failing = report.checks.filter((c) => !c.pass);
      if (failing.length > 0) {
        console.warn(
          `[branding] the ${theme} colours miss WCAG AA: ` +
            failing.map((c) => `${c.id} ${formatRatio(c.ratio)}:1 (needs ${c.min}:1)`).join(', '),
        );
      }
    }
  }

  /** Caches the name, colours and logo id for theme-init.js; storage may be off or full. */
  private remember(branding: Branding): void {
    try {
      // Reading `localStorage` itself throws where storage is blocked.
      this.document.defaultView?.localStorage.setItem(
        BRANDING_CACHE_KEY,
        JSON.stringify({
          name: branding.name,
          vars: brandingVars(branding),
          ...(branding.logoId === null ? {} : { logoId: branding.logoId }),
        }),
      );
    } catch {
      // No cache: the next visit paints the default brand until the gateway answers.
    }
  }
}

function colorsOf(branding: Branding, theme: PaletteTheme): ThemeColors {
  return { accent: branding.primaryColor[theme], secondary: branding.secondaryColor[theme] };
}

/**
 * The custom properties for `branding`, per theme: accent, the text on it,
 * secondary, and the neutrals derived from the accent. All `#rrggbb`.
 */
export function brandingVars(branding: Branding): Record<string, string> {
  const vars: Record<string, string> = {};
  for (const theme of PALETTE_THEMES) {
    const report = checkTheme(theme, colorsOf(branding, theme));
    vars[`--pl-brand-accent-${theme}`] = report.colors.accent;
    vars[`--pl-brand-on-accent-${theme}`] = report.onAccent;
    vars[`--pl-brand-secondary-${theme}`] = report.colors.secondary;
    for (const [name, key] of Object.entries(NEUTRAL_VARS)) {
      vars[`--pl-brand-${name}-${theme}`] = report.neutrals[key];
    }
  }
  return vars;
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
    // Only the gateway names an uploaded logo, and decides about the cow.
    logoId: null,
    mascot: false,
  };
}

/**
 * `base` with the valid fields of the gateway's branding (BrandingResponse)
 * on top: product name, colours, and the uploaded logo's id (absent or
 * malformed: none, the file's logos apply), and the cow (absent, from a
 * gateway that predates her: shown).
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
    logoId: isLogoId(raw['logoId']) ? raw['logoId'] : null,
    mascot: raw['mascot'] !== false,
  };
}

/** True for an asset id as the gateway generates it: 32 lower-case hex digits. */
export function isLogoId(value: unknown): value is string {
  return typeof value === 'string' && LOGO_ID_PATTERN.test(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * A display name. One with `{{` is refused: translations insert the name as a
 * parameter, and Transloco interpolates it again, which can loop forever.
 */
function text(value: unknown, fallback: string): string {
  return typeof value === 'string' && value.trim() !== '' && !value.includes('{{')
    ? value.trim().slice(0, 60)
    : fallback;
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
