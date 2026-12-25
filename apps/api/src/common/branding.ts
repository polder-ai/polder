/**
 * Branding: the top-level `branding` section of `polder.yaml` and the runtime settings that
 * override it (settings/settings.service.ts).
 *
 * - `productName` (default "Polder AI"): page titles, the logo's alt text, the sign-in texts.
 *   After NFC normalization and trimming, 1 to 60 characters, without control, format or
 *   separator characters (newlines, zero-width, bidi overrides), without `<` and `>`, and without
 *   `{{` or `}}`. The web app renders it as text, never as HTML, and passes it into translated
 *   texts as an interpolation value that Transloco would interpolate again (a `{{` could loop
 *   forever, #268); the rule keeps it on one visible line.
 * - `colors.{light,dark}.{accent,secondary}`: `#rrggbb`. Only the format is checked here and
 *   for polder.yaml; a change through PUT /api/settings must also pass the WCAG 2.2 AA contrast
 *   gate of common/palette.ts (SettingsService), as the settings page does before it saves.
 * - `mascot` (default true): whether the web app shows the cow on the start screen. Only on or
 *   off: her looks are fixed and take no brand color.
 *
 * No runtime imports: configuration.ts imports this file, and the TypeORM CLI loads that.
 */

export interface BrandingColorsConfig {
  accent: string;
  secondary: string;
}

export interface BrandingConfig {
  productName: string;
  colors: { light: BrandingColorsConfig; dark: BrandingColorsConfig };
  mascot: boolean;
}

/**
 * The web app's built-in palette (tokens.css): accent = brand green, secondary = an amber that
 * reads as text on both themes. Equal to DEFAULT_PALETTE of common/palette.ts (palette.spec.ts).
 */
export const DEFAULT_BRANDING: Readonly<BrandingConfig> = Object.freeze({
  productName: 'Polder AI',
  colors: {
    light: { accent: '#2a7354', secondary: '#7a5810' },
    dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
  },
  mascot: true,
});

/** Longest product name, in code points after NFC normalization and trimming. */
export const PRODUCT_NAME_MAX_LENGTH = 60;

const HEX_COLOR = /^#[0-9a-f]{6}$/i;
const INVISIBLE_OR_MARKUP = /[\p{C}\p{Zl}\p{Zp}<>]/u;
const TEMPLATE_DELIMITER = /\{\{|\}\}/;

/**
 * Whether `text` holds `{{` or `}}`: Transloco would interpolate it again when the web app passes
 * it into a translated text (#268).
 */
export function hasTemplateDelimiter(text: string): boolean {
  return TEMPLATE_DELIMITER.test(text);
}

/**
 * Returns `raw` NFC-normalized and trimmed, or throws an Error saying why it is not a valid
 * product name. The message starts with what is wrong, so callers can prefix the key.
 */
export function normalizeProductName(raw: unknown): string {
  if (typeof raw !== 'string') {
    throw new Error(`must be a string, got ${typeof raw}`);
  }
  const name = raw.normalize('NFC').trim();
  const length = [...name].length;
  if (length < 1 || length > PRODUCT_NAME_MAX_LENGTH) {
    throw new Error(`must be 1 to ${PRODUCT_NAME_MAX_LENGTH} characters, got ${length}`);
  }
  if (INVISIBLE_OR_MARKUP.test(name)) {
    throw new Error('must not contain control, invisible or line-break characters, or < >');
  }
  if (hasTemplateDelimiter(name)) {
    throw new Error('must not contain {{ or }}');
  }
  return name;
}

/** Returns `raw` as a lower-case `#rrggbb`, or throws an Error saying why it is not one. */
export function normalizeHexColor(raw: unknown): string {
  if (typeof raw !== 'string' || !HEX_COLOR.test(raw.trim())) {
    throw new Error(
      `must be a color in the form #rrggbb, got ${typeof raw === 'string' ? JSON.stringify(raw.slice(0, 20)) : typeof raw}`,
    );
  }
  return raw.trim().toLowerCase();
}
